from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import select, func, text
from typing import Optional, List
import re
import html as html_lib
import os
import requests
from urllib.parse import unquote
import xmltodict
import csv
from pathlib import Path

from db.database import get_db
from models.pill import Pill, PillIngredient, Ingredient, PillExtraInfo
from models.interaction import PillInteractionLocal
from models.medication import MedicationPlan, MedicationSchedule
from schemas.pill import (
    PillLookupResponse,
    PillBasicSchema,
    PillIngredientSchema,
    MedicationPlanSchema,
    MedicationScheduleSchema,
    PillBriefResponse,
    PillMiniResponse,
)


router = APIRouter(prefix="/pills", tags=["pills"])


def _norm_code(s: Optional[str]) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", (s or "").strip()).upper()


def _strip_artifacts(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    t = str(text)
    # Remove common UI/nav garbage
    t = re.sub(r"<!--[\s\S]*?-->", " ", t)
    t = re.sub(r"폴딩 버튼", " ", t)
    t = re.sub(r"(PDF|XML|HTML)다운로드", " ", t)
    t = re.sub(r"변경이력", " ", t)
    t = re.sub(r"(전체메뉴닫기|의약품 기본정보|원료약품 및 분량|의약품제품정보 상세보기)", " ", t)
    t = re.sub(r"-{2,}>?", " ", t)  # '-->' remnants
    # Remove table/nav phrases commonly leaking into storage
    t = re.sub(r"(DUR|ATC\s*코드|보험\s*약가)", " ", t, flags=re.IGNORECASE)
    # Remove leading Q/A-style question like '... 보관해야 합니까?'
    t = re.sub(r"^.*?해야\s*합니까\?\s*", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t or None


def _clean_drb_text(text: Optional[str]) -> Optional[str]:
    """Remove e약은요 고정 안내문/면책 문구 등 비내용 텍스트."""
    if not text:
        return None
    t = str(text)
    # Remove e약은요 banner/disclaimer blocks
    t = re.sub(r"e약은요\s*정보", " ", t)
    t = re.sub(r"정보\s*수정일자\s*[:：].*", " ", t)
    t = re.sub(r"일반소비자.*?이해하기\s*쉬운\s*의약품\s*정보.*?제공.*?", " ", t)
    t = re.sub(r"의약품에\s*관한\s*모든\s*내용을\s*담고\s*있지.*?참고하시기\s*바랍니다\.", " ", t)
    t = re.sub(r"본\s*정보는\s*법적\s*효력을\s*가지지.*?아닙니다\.", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t or None


def _extract_sections_from_html(html: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Extract (effect, dosage, warnings, storage) from MFDS detail HTML.
    Uses labeled headings and stops at next known heading/section label.
    """
    s = re.sub(r"<!--[\s\S]*?-->", " ", html)
    s = re.sub(r"<script[\s\S]*?</script>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"<style[\s\S]*?</style>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    eff_pat = r"(효능\s*효과|효능효과|효능·효과)"
    dos_pat = r"(용법\s*용량|용법용량|용법·용량)"
    wrn_pat = r"(사용상의\s*주의사항|주의사항|경고)"
    sto_pat = r"(보관\s*방법|저장\s*방법|보관|저장)"
    stops = [eff_pat, dos_pat, wrn_pat, sto_pat, r"재심사", r"RMP", r"보험", r"기타", r"사용기간", r"포장\s*정보", r"보험\s*약가"]

    def clip(start_pat: str, stop_pats: list[str]) -> Optional[str]:
        try:
            m = re.search(start_pat, s)
            if not m:
                return None
            start = m.end()
            end = len(s)
            for ep in stop_pats:
                me = re.search(ep, s[start:])
                if me:
                    end = start + me.start()
                    break
            return _strip_artifacts(s[start:end])
        except Exception:
            return None

    eff = clip(eff_pat, stops)
    dos = clip(dos_pat, [wrn_pat, sto_pat] + stops)
    wrn = clip(wrn_pat, [sto_pat] + stops)
    sto = clip(sto_pat, [wrn_pat, dos_pat] + stops)
    return eff, dos, wrn, sto


def _sanitize_storage_text(s: Optional[str]) -> Optional[str]:
    """Sanitize storage text: keep only storage-related content and drop trailing meta sections
    like '재심사/RMP/보험/기타정보/사용기간/포장 정보/보험 약가/ATC/DUR'. Also remove generic
    leading labels like '및 취급상의 주의사항'.
    """
    s = _strip_artifacts(s)
    if not s:
        return None
    # If it's a generic handling caution section, skip entirely
    if re.search(r"취급상의\s*주의사항", s):
        return None
    # Cut at first occurrence of trailing meta labels
    cut_pat = r"(재심사|RMP|보험|기타정보|사용기간|포장\s*정보|보험\s*약가|ATC\s*코드|DUR)"
    m = re.search(cut_pat, s)
    if m:
        s = s[: m.start()].strip()
    # Remove leading generic labels
    s = re.sub(r"^(및\s*)?취급상의\s*주의사항\s*:?\s*", "", s)
    s = re.sub(r"^저장\s*방법\s*:?\s*", "", s)
    s = re.sub(r"^보관\s*방법\s*:?\s*", "", s)
    s = re.sub(r"^보관\s*:?\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def _sanitize_warnings_text(s: Optional[str]) -> Optional[str]:
    """Sanitize warnings: drop disclaimers and remove contaminating headings like '효능효과/용법용량'.
    Prefer content after a warnings label when present. If the content clearly
    looks like 효능/용법 only (no warnings keywords), drop it to avoid misclassification.
    """
    raw = _strip_artifacts(s)
    if not raw:
        return None
    # If there is no warnings keyword but contains efficacy/usage markers, treat as misclassified and drop
    if not re.search(r"(사용상의\s*주의사항|주의사항|경고)", raw) and re.search(r"(효능\s*효과|효능효과|용법\s*용량|용법용량)", raw):
        return None
    # If both efficacy/usage and warnings labels exist, clip from the first warnings label
    m_label = re.search(r"(사용상의\s*주의사항|주의사항|경고)\s*:?", raw)
    if m_label:
        raw = raw[m_label.end():]
    s = _clean_drb_text(raw)
    if not s:
        return None
    # Prefer content after an explicit warnings heading
    m = re.search(r"(사용상의\s*주의사항|주의사항|경고)\s*:?\s*(.*)$", s)
    if m:
        s = m.group(2).strip()
    # Remove stray headings
    s = re.sub(r"(효능\s*효과|효능효과|효능·효과)\s*", " ", s)
    s = re.sub(r"(용법\s*용량|용법용량|용법·용량)\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # If still dominated by efficacy/usage tokens, drop
    if re.search(r"^(효능\s*효과|효능효과|용법\s*용량|용법용량)\b", s):
        return None
    return s or None


def _is_noinfo_marker(s: Optional[str]) -> bool:
    """Detect generic placeholder text like '의약품 조제 또는 제조용'.
    Returns True if the string is effectively only that marker (ignoring whitespace/punctuation).
    """
    if not s:
        return False
    t = str(s)
    t = re.sub(r"\s+", " ", t).strip()
    # strip leading bullets/dashes and trailing punctuation
    t = re.sub(r"^[•▪・·\-\s]+", "", t)
    # remove leading section labels like '효능효과', '효능 효과', '용법 용량'
    t = re.sub(r"^(효능\s*효과|용법\s*용량)\s*:?\s*", "", t)
    t = re.sub(r"[\s\.,;:~]+$", "", t)
    return re.fullmatch(r"의약품\s*조제\s*또는\s*제조용", t) is not None


def _maybe_insert_pill_from_csv_by_imprint(db: Session, code: str) -> Optional[Pill]:
    """If a pill with the given imprint code isn't in DB, try to find it
    in the local MFDS CSV (낱알식별) and upsert it into `pills`.

    Env var `PILL_CSV_PATH` can override the CSV path; default is
    `OpenData_PotOpenTabletIdntfcC20251030.csv` in CWD if present.
    """
    csv_path = os.getenv("PILL_CSV_PATH", "OpenData_PotOpenTabletIdntfcC20251030.csv")
    p = Path(csv_path)
    if not p.exists():
        return None

    target = _norm_code(code)
    try:
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Candidate imprint fields in MFDS CSV
                im_front = (row.get("표기내용앞") or row.get("표시앞") or "").strip()
                im_back = (row.get("표기내용뒤") or row.get("표시뒤") or "").strip()
                n_front = _norm_code(im_front)
                n_back = _norm_code(im_back)
                if not (n_front or n_back):
                    continue
                if target and (target == n_front or target == n_back or target in (n_front + n_back)):
                    # Build minimal pill data from this row
                    name = (row.get("품목명") or "").strip() or None
                    brand = (row.get("업소명") or "").strip() or None
                    category = (row.get("분류명") or "").strip() or None
                    form = (row.get("의약품제형") or row.get("제형코드명") or "").strip() or None
                    shape = (row.get("성상") or "").strip() or None
                    color_front = (row.get("색상앞") or "").strip()
                    color_back = (row.get("색상뒤") or "").strip()
                    color = " / ".join([c for c in (color_front, color_back) if c]) or None
                    imprint = " | ".join([x for x in [im_front, im_back] if x]) or None
                    image_url = (row.get("큰제품이미지") or row.get("큰 제품 이미지") or "").strip() or None
                    external_code = (row.get("품목일련번호") or row.get("표준코드") or "").strip() or None

                    # Upsert into DB by external_code when available; else insert as new row
                    if external_code:
                        db.execute(
                            text(
                                """
                                INSERT INTO pills (external_code, name, brand, category, form, shape, color, imprint, image_url, is_active, created_at, updated_at)
                                VALUES (:external_code, :name, :brand, :category, :form, :shape, :color, :imprint, :image_url, TRUE, now(), now())
                                ON CONFLICT (external_code) DO UPDATE SET
                                  name=EXCLUDED.name,
                                  brand=EXCLUDED.brand,
                                  category=EXCLUDED.category,
                                  form=EXCLUDED.form,
                                  shape=EXCLUDED.shape,
                                  color=EXCLUDED.color,
                                  imprint=EXCLUDED.imprint,
                                  image_url=EXCLUDED.image_url,
                                  updated_at=now()
                                """
                            ),
                            {
                                "external_code": external_code,
                                "name": name,
                                "brand": brand,
                                "category": category,
                                "form": form,
                                "shape": shape,
                                "color": color,
                                "imprint": imprint,
                                "image_url": image_url,
                            },
                        )
                    else:
                        db.execute(
                            text(
                                """
                                INSERT INTO pills (external_code, name, brand, category, form, shape, color, imprint, image_url, is_active, created_at, updated_at)
                                VALUES (NULL, :name, :brand, :category, :form, :shape, :color, :imprint, :image_url, TRUE, now(), now())
                                """
                            ),
                            {
                                "name": name,
                                "brand": brand,
                                "category": category,
                                "form": form,
                                "shape": shape,
                                "color": color,
                                "imprint": imprint,
                                "image_url": image_url,
                            },
                        )
                    db.commit()
                    # Re-query by imprint exact/ilike to fetch ORM model
                    pill = db.scalar(select(Pill).where(Pill.imprint == imprint).order_by(Pill.name))
                    if not pill and imprint:
                        pill = db.scalar(
                            select(Pill)
                            .where(Pill.imprint.ilike(f"%{imprint}%"))
                            .order_by(func.length(Pill.imprint).asc(), Pill.name)
                        )
                    return pill
    except Exception:
        # Any CSV/parsing/DB error: fail silently and return None
        return None


@router.get("/by-imprint", response_model=PillLookupResponse)
def get_pill_by_imprint(
    code: str = Query(..., description="Pill identification imprint code"),
    user_id: Optional[str] = Query(None, description="UUID of user to include personalized plans"),
    db: Session = Depends(get_db),
):
    # 1) Find pill by exact imprint; fallback to external_code
    # Normalize query code (remove spaces, hyphens, pipes)
    q_norm = _norm_code(code)

    pill: Pill | None = None
    # 0) Exact match on imprint or external_code
    pill = db.scalar(select(Pill).where(Pill.imprint == code).order_by(Pill.name))
    if not pill:
        pill = db.scalar(select(Pill).where(Pill.external_code == code).order_by(Pill.name))
    # 1) Normalized match: strip non-alnum on both sides and compare (strict)
    if not pill and q_norm:
        try:
            pill = db.execute(
                text(
                    """
                    SELECT * FROM pills
                    WHERE upper(regexp_replace(coalesce(imprint,''), '[^0-9A-Za-z]', '', 'g')) = :norm
                    ORDER BY length(coalesce(imprint,'')) ASC, name ASC
                    LIMIT 1
                    """
                ),
                {"norm": q_norm},
            ).mappings().first()
            if pill:
                # convert RowMapping to model via re-query for consistent schema usage
                pill = db.get(Pill, pill["id"])  # type: ignore[index]
        except Exception:
            pill = None
    # 2) (Removed) do not use contains matching to avoid false positives like GUJU -> GUJUFCS
    # 3) Last resort: search by name containing the code (rare but helpful)
    if not pill and code:
        pill = db.scalar(
            select(Pill)
            .where(Pill.name.ilike(f"%{code}%"))
            .order_by(func.length(Pill.name).asc())
        )
    if not pill:
        # Last resort: try to ingest once from local CSV by imprint code
        pill = _maybe_insert_pill_from_csv_by_imprint(db, code)
    if not pill:
        return PillLookupResponse(query_code=code, pill=None, user_plans=[])

    # Ingredients
    rows = db.execute(
        select(Ingredient.name, PillIngredient.strength_value, PillIngredient.strength_unit)
        .join(PillIngredient, PillIngredient.ingredient_id == Ingredient.id)
        .where(PillIngredient.pill_id == pill.id)
        .order_by(Ingredient.name)
    ).all()
    ingredients = [
        PillIngredientSchema(name=r[0], strength_value=float(r[1]) if r[1] is not None else None, strength_unit=r[2])
        for r in rows
    ]

    pill_schema = PillBasicSchema(
        id=pill.id,
        name=pill.name,
        brand=pill.brand,
        category=pill.category,
        form=pill.form,
        shape=pill.shape,
        color=pill.color,
        imprint=pill.imprint,
        image_url=pill.image_url,
        ingredients=ingredients,
    )
    # Load extra info from DB if present
    try:
        extra = db.scalar(select(PillExtraInfo).where(PillExtraInfo.pill_id == pill.id))
        if extra:
            pill_schema.description = extra.description
            pill_schema.effect_url = extra.effect_url
            pill_schema.dosage_url = extra.dosage_url
            pill_schema.notice_url = extra.notice_url
            # Also hydrate short summaries from DB cache if not already filled
            def _use(txt: Optional[str]) -> Optional[str]:
                if not txt:
                    return None
                s = str(txt)
                # Skip legacy link placeholders
                if "http://" in s or "https://" in s or "첨부 문서 참조" in s:
                    return None
                return s
            if not pill_schema.effect_summary_short:
                pill_schema.effect_summary_short = _use(getattr(extra, "effect_summary_short", None))
            if not pill_schema.dosage_summary_short:
                pill_schema.dosage_summary_short = _use(getattr(extra, "dosage_summary_short", None))
            if not pill_schema.warnings_summary_short:
                pill_schema.warnings_summary_short = _use(getattr(extra, "warnings_summary_short", None))
    except Exception:
        pass

    # 2) Enrich with DrbEasyDrugInfoService (15075057) summaries if available
    def _clean_text(s: str) -> str:
        s = html_lib.unescape(s)
        s = re.sub(r"<[^>]+>", " ", s)  # strip HTML tags if any
        s = s.replace('\r', '\n')
        s = re.sub(r"[\t\xa0]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s

    def _bulletize(s: str) -> List[str]:
        # split by common bullet/line separators
        parts = re.split(r"[\n\r]+|[•▪・·]\s*|\s*-{1,2}\s+|\s*\u2022\s*|\s*\u25CF\s*|\s*\u00B7\s*", s)
        bullets = [p.strip() for p in parts if p and len(p.strip()) > 0]
        return bullets

    def _sentences(s: str) -> List[str]:
        # simple sentence splitter for ko/en
        parts = re.split(r"(?<=[\.!?。])\s+", s)
        return [p.strip() for p in parts if p and len(p.strip()) > 0]

    def _summarize(txt: Optional[str], max_chars: int = 280, max_lines: int = 3) -> Optional[str]:
        if not txt:
            return None
        s = _clean_text(str(txt))
        # try bullets first
        bullets = _bulletize(s)
        if bullets and len(bullets) > 1:
            out = []
            total = 0
            for b in bullets:
                if not b:
                    continue
                if len(out) >= max_lines:
                    break
                if total + len(b) + (3 if out else 0) > max_chars:
                    break
                out.append(b)
                total += len(b)
            if out:
                return " \n".join(out)
        # else use first sentences
        sents = _sentences(s)
        if sents:
            out = []
            total = 0
            for sent in sents:
                if len(out) >= max_lines:
                    break
                if total + len(sent) + (1 if out else 0) > max_chars:
                    break
                out.append(sent)
                total += len(sent)
            if out:
                return " ".join(out)
        # fallback: hard truncate
        return (s[:max_chars].rstrip() + '…') if len(s) > max_chars else s

    try:
        key_raw = os.getenv("DRB_SERVICE_KEY")
        key = unquote(key_raw) if key_raw else None
        if key:
            base = os.getenv("DRB_BASE", "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService")
            url = f"{base}/getDrbEasyDrugList"
            params = {
                "serviceKey": key,
                "type": "json",
                "pageNo": 1,
                "numOfRows": 10,
                "itemName": pill_schema.name,
            }
            resp = requests.get(url, params=params, timeout=5)
            extras = None
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = xmltodict.parse(resp.text)
                try:
                    items = (
                        data.get("body", {})
                        .get("items", {})
                        .get("item", [])
                    )
                    if isinstance(items, dict):
                        items = [items]
                    # pick first item whose itemName matches closely
                    def norm(s: str) -> str:
                        return "".join(ch for ch in (s or "") if ch.isalnum()).lower()
                    target = norm(pill_schema.name)
                    chosen = None
                    for it in items:
                        nm = it.get("itemName") or it.get("ITEM_NAME") or ""
                        if norm(nm) == target:
                            chosen = it
                            break
                    if not chosen and items:
                        chosen = items[0]
                    if chosen:
                        extras = {
                            "effect_summary": chosen.get("efcyQesitm"),
                            "dosage_summary": chosen.get("useMethodQesitm"),
                            "warnings_summary": (chosen.get("atpnWarnQesitm") or "") + ("\n" + chosen.get("atpnQesitm") if chosen.get("atpnQesitm") else ""),
                            "interactions_summary": chosen.get("intrcQesitm"),
                            "side_effects_summary": chosen.get("seQesitm"),
                            "storage_summary": chosen.get("depositMethodQesitm"),
                        }
                except Exception:
                    extras = None
            if extras:
                pill_schema.effect_summary = _clean_drb_text(extras.get("effect_summary"))
                pill_schema.dosage_summary = _clean_drb_text(extras.get("dosage_summary"))
                pill_schema.warnings_summary = _clean_drb_text(extras.get("warnings_summary"))
                pill_schema.interactions_summary = _clean_drb_text(extras.get("interactions_summary"))
                pill_schema.side_effects_summary = _clean_drb_text(extras.get("side_effects_summary"))
                pill_schema.storage_summary = _clean_drb_text(extras.get("storage_summary"))
                # Compact variants
                pill_schema.effect_summary_short = _summarize(pill_schema.effect_summary)
                pill_schema.dosage_summary_short = _summarize(pill_schema.dosage_summary)
                # For warnings short, prefer first lines without disclaimer
                pill_schema.warnings_summary_short = _summarize(pill_schema.warnings_summary)
    except Exception:
        # ignore enrichment errors; keep base data
        pass

    # 2-b) Fallback to DUR product info for CHART/links if DrbEasy not available
    try:
        if not (pill_schema.effect_summary or pill_schema.dosage_summary):
            dur_key_raw = os.getenv("DUR_ITEM_SERVICE_KEY") or os.getenv("DUR_SERVICE_KEY")
            dur_key = unquote(dur_key_raw) if dur_key_raw else None
            if dur_key:
                dur_base = os.getenv("DUR_ITEM_BASE", "https://apis.data.go.kr/1471000/DURPrdlstInfoService03")
                url = f"{dur_base}/getDurPrdlstInfoList03"
                params = {
                    "serviceKey": dur_key,
                    "type": "json",
                    "pageNo": 1,
                    "numOfRows": 10,
                    "itemName": pill_schema.name,
                }
                resp = requests.get(url, params=params, timeout=5)
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except Exception:
                        data = xmltodict.parse(resp.text)
                    items = (
                        data.get("body", {})
                        .get("items", [])
                    )
                    if isinstance(items, dict):
                        items = [items]
                    # unify key case
                    def g(it, k):
                        return it.get(k) or it.get(k.upper())
                    def norm(s: str) -> str:
                        return "".join(ch for ch in (s or "") if ch.isalnum()).lower()
                    target = norm(pill_schema.name)
                    chosen = None
                    for it in items:
                        nm = g(it, "ITEM_NAME")
                        if norm(nm) == target:
                            chosen = it
                            break
                    if not chosen and items:
                        chosen = items[0]
                    if chosen:
                        pill_schema.description = g(chosen, "CHART")
                        pill_schema.effect_url = g(chosen, "EE_DOC_ID")
                        pill_schema.dosage_url = g(chosen, "UD_DOC_ID")
                        pill_schema.notice_url = g(chosen, "NB_DOC_ID")
    except Exception:
        pass

    # 2-c) Prototype: Parse DUR document viewer pages (EE/UD/NB) to fill text summaries
    try:
        def _fetch_and_clean(url: Optional[str]) -> Optional[str]:
            if not url:
                return None
            try:
                to = float(os.getenv("DUR_PARSE_TIMEOUT", "5"))
                r = requests.get(url, timeout=to)
                if r.status_code != 200:
                    return None
                # Best-effort: many viewer pages are HTML; strip tags
                txt = r.text
                # Some viewers embed JSON with content; keep simple for prototype
                s = re.sub(r"<script[\s\S]*?</script>", " ", txt, flags=re.IGNORECASE)
                s = re.sub(r"<style[\s\S]*?</style>", " ", s, flags=re.IGNORECASE)
                s = re.sub(r"<[^>]+>", " ", s)
                s = re.sub(r"[\t\r\xa0]+", " ", s)
                s = re.sub(r"\s+", " ", s).strip()
                # Heuristic: truncate to reasonable size
                return s[:4000]
            except Exception:
                return None

        # Only attempt if summaries are still empty
        if not pill_schema.effect_summary:
            raw = _fetch_and_clean(pill_schema.effect_url)
            if raw:
                pill_schema.effect_summary = raw
                pill_schema.effect_summary_short = pill_schema.effect_summary_short or _summarize(raw)
        if not pill_schema.dosage_summary:
            raw = _fetch_and_clean(pill_schema.dosage_url)
            if raw:
                pill_schema.dosage_summary = raw
                pill_schema.dosage_summary_short = pill_schema.dosage_summary_short or _summarize(raw)
        if not pill_schema.warnings_summary:
            raw = _fetch_and_clean(pill_schema.notice_url)
            if raw:
                pill_schema.warnings_summary = raw
                pill_schema.warnings_summary_short = pill_schema.warnings_summary_short or _summarize(raw)
    except Exception:
        # Prototype best-effort; ignore parsing errors
        pass

    # 2-d) If still empty, synchronously fetch MFDS cache by itemSeq and persist for future
    try:
        if not (pill_schema.effect_summary_short or pill_schema.dosage_summary_short or pill_schema.warnings_summary_short):
            item_seq = getattr(pill, "external_code", None)
            if item_seq and str(item_seq).isdigit():
                base = "https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetailCache"
                r = requests.get(base, params={"cacheSeq": str(item_seq)}, timeout=float(os.getenv("MFDS_CACHE_TIMEOUT", "8")))
                eff = dos = warn = None
                data = None
                try:
                    data = r.json()
                except Exception:
                    data = None
                def _clean_mfds_text(s: Optional[str]) -> Optional[str]:
                    if not s:
                        return None
                    t = str(s)
                    t = re.sub(r"폴딩 버튼", " ", t)
                    t = re.sub(r"(PDF|XML|HTML)다운로드", " ", t)
                    t = re.sub(r"변경이력", " ", t)
                    t = re.sub(r"(효능효과|효능·효과|용법용량|용법·용량|사용상의\s*주의사항)\s*", " ", t)
                    t = re.sub(r"\s+", " ", t).strip()
                    return t or None
                if isinstance(data, dict) and data:
                    def g(obj: dict, k: str) -> Optional[str]:
                        return (obj.get(k) or obj.get(k.upper()) or None)
                    item = data
                    if not g(item, "efcyQesitm") and "body" in data:
                        body = data.get("body") or {}
                        items = body.get("items") if isinstance(body, dict) else None
                        if isinstance(items, dict):
                            item = items.get("item") or items
                        elif isinstance(items, list) and items:
                            item = items[0]
                        else:
                            item = {}
                    eff = _clean_mfds_text(g(item, "efcyQesitm"))
                    dos = _clean_mfds_text(g(item, "useMethodQesitm"))
                    warn = _clean_mfds_text(((g(item, "atpnWarnQesitm") or "") + ("\n" + g(item, "atpnQesitm") if g(item, "atpnQesitm") else "")))
                    intr = _clean_mfds_text(g(item, "intrcQesitm"))
                    store = _clean_mfds_text(g(item, "depositMethodQesitm"))
                else:
                    html = r.text or ""
                    eff, dos, warn, store = _extract_sections_from_html(html)
                eff_s = _summarize(eff) if eff else None
                dos_s = _summarize(dos) if dos else None
                warn_s = _summarize(warn) if warn else None
                # De-duplicate: avoid identical effect/warnings
                def _norm_eq(a: Optional[str], b: Optional[str]) -> bool:
                    if not a or not b:
                        return False
                    return re.sub(r"\s+", " ", a).strip() == re.sub(r"\s+", " ", b).strip()

                if _norm_eq(eff, warn):
                    # Keep effect; drop warnings if identical
                    warn = None
                    warn_s = None

                # Update response (full and short variants)
                pill_schema.effect_summary_short = pill_schema.effect_summary_short or eff_s
                pill_schema.dosage_summary_short = pill_schema.dosage_summary_short or dos_s
                pill_schema.warnings_summary_short = pill_schema.warnings_summary_short or warn_s
                if eff:
                    pill_schema.effect_summary = pill_schema.effect_summary or eff
                if dos:
                    pill_schema.dosage_summary = pill_schema.dosage_summary or dos
                if warn:
                    pill_schema.warnings_summary = pill_schema.warnings_summary or warn
                # If available from MFDS JSON, also set interactions/storage full
                try:
                    if 'intr' in locals() and intr and not pill_schema.interactions_summary:
                        pill_schema.interactions_summary = intr
                    if 'store' in locals() and store:
                        pill_schema.storage_summary = pill_schema.storage_summary or store
                        # short storage (for uniformity), using same summarizer
                        if not getattr(pill_schema, 'storage_summary_short', None):
                            try:
                                pill_schema.storage_summary_short = _summarize(store)
                            except Exception:
                                pass
                except Exception:
                    pass
                # Persist to DB for subsequent calls
                try:
                    db.execute(
                        text(
                            """
                            INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at,
                                                         effect_summary_short, dosage_summary_short, warnings_summary_short)
                            VALUES (:pid, NULL, NULL, NULL, NULL, now(), :ef, :ds, :wr)
                            ON CONFLICT (pill_id) DO UPDATE SET
                              effect_summary_short = COALESCE(pill_extra_info.effect_summary_short, EXCLUDED.effect_summary_short),
                              dosage_summary_short = COALESCE(pill_extra_info.dosage_summary_short, EXCLUDED.dosage_summary_short),
                              warnings_summary_short = COALESCE(pill_extra_info.warnings_summary_short, EXCLUDED.warnings_summary_short),
                              updated_at = now()
                            """
                        ),
                        {"pid": pill.id, "ef": eff_s, "ds": dos_s, "wr": warn_s},
                    )
                    db.commit()
                except Exception:
                    pass
    except Exception:
        pass

    # 3) If user_id provided, include active plans + schedules
    user_plans: List[MedicationPlanSchema] = []
    try:
        if user_id:
            plans = db.execute(
                select(MedicationPlan)
                .where((MedicationPlan.user_id == user_id) & (MedicationPlan.pill_id == pill.id) & (MedicationPlan.active == True))
                .order_by(MedicationPlan.start_date.desc())
            ).scalars().all()

            if plans:
                plan_ids = [p.id for p in plans]
                sched_rows = db.execute(
                    select(MedicationSchedule)
                    .where(MedicationSchedule.plan_id.in_(plan_ids))
                    .order_by(MedicationSchedule.plan_id, MedicationSchedule.time_of_day)
                ).scalars().all()
                schedules_by_plan: dict[int, List[MedicationScheduleSchema]] = {}
                for s in sched_rows:
                    schedules_by_plan.setdefault(s.plan_id, []).append(
                        MedicationScheduleSchema(
                            time_of_day=s.time_of_day,
                            days_of_week=list(s.days_of_week) if s.days_of_week is not None else None,
                            interval_days=s.interval_days,
                        )
                    )

                for p in plans:
                    user_plans.append(
                        MedicationPlanSchema(
                            id=p.id,
                            start_date=p.start_date,
                            end_date=p.end_date,
                            units_per_dose=float(p.units_per_dose) if p.units_per_dose is not None else None,
                            dosage_text=p.dosage_text,
                            timezone=p.timezone,
                            schedules=schedules_by_plan.get(p.id, []),
                        )
                    )
    except Exception:
        # If medication tables are not present (simplified schema), return empty
        user_plans = []

    return PillLookupResponse(query_code=code, pill=pill_schema, user_plans=user_plans)


@router.get("/brief", response_model=PillBriefResponse)
def get_pill_brief(
    code: str = Query(..., description="Pill identification imprint or external_code"),
    db: Session = Depends(get_db),
):
    q_norm = _norm_code(code)
    pill: Pill | None = None
    pill = db.scalar(select(Pill).where(Pill.imprint == code).order_by(Pill.name))
    if not pill:
        pill = db.scalar(select(Pill).where(Pill.external_code == code).order_by(Pill.name))
    if not pill and code:
        pill = db.scalar(
            select(Pill)
            .where(Pill.imprint.ilike(f"%{code}%"))
            .order_by(func.length(Pill.imprint).asc(), Pill.name)
        )
    if not pill and q_norm:
        try:
            row = db.execute(
                text(
                    "SELECT id FROM pills WHERE upper(regexp_replace(coalesce(imprint,''),'[^0-9A-Za-z]','', 'g')) = :n ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"
                ),
                {"n": q_norm},
            ).first()
            if row:
                pill = db.get(Pill, row[0])
        except Exception:
            pill = None
    if not pill:
        raise HTTPException(status_code=404, detail="Pill not found for given code")

    eff_full = None
    usage_full = None
    warnings_full = None
    storage_full = None
    try:
        extra = db.scalar(select(PillExtraInfo).where(PillExtraInfo.pill_id == pill.id))
        if extra:
            # Prefer short summaries from cache (DB)
            eff_full = getattr(extra, "effect_summary_short", None) or None
            usage_full = getattr(extra, "dosage_summary_short", None) or None
            warnings_full = getattr(extra, "warnings_summary", None) or getattr(extra, "warnings_summary_short", None) or None
            # description은 CHART(성상)에 가까워 보관과 무관할 수 있어 사용하지 않음
            storage_full = None
    except Exception:
        pass

    # If storage not present, try cached pill_summaries first, then MFDS cache and persist
    if not storage_full:
        try:
            row = db.execute(
                text(
                    "SELECT summary FROM pill_summaries WHERE pill_id=:pid AND model_name IN ('mfds_storage','storage') ORDER BY created_at DESC LIMIT 1"
                ),
                {"pid": pill.id},
            ).first()
            if row and row[0]:
                storage_full = str(row[0])
        except Exception:
            storage_full = storage_full or None

    # If still missing effect/usage/warnings/storage or if warnings look contaminated, fetch from MFDS
    def _looks_contaminated_warnings(s: Optional[str]) -> bool:
        if not s:
            return False
        txt = str(s)
        has_eff = re.search(r"(효능\s*효과|효능효과)", txt) is not None
        has_dos = re.search(r"(용법\s*용량|용법용량)", txt) is not None
        has_warn_label = re.search(r"(사용상의\s*주의사항|주의사항|경고)", txt) is not None
        return (has_eff or has_dos) and not has_warn_label

    if not (eff_full and usage_full and warnings_full and storage_full) or _looks_contaminated_warnings(warnings_full):
        try:
            item_seq = getattr(pill, "external_code", None)
            if item_seq and str(item_seq).isdigit():
                base = "https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetailCache"
                r = requests.get(base, params={"cacheSeq": str(item_seq)}, timeout=float(os.getenv("MFDS_CACHE_TIMEOUT", "8")))
                data = None
                try:
                    data = r.json()
                except Exception:
                    data = None
                def _clean(s: Optional[str]) -> Optional[str]:
                    if not s:
                        return None
                    t = str(s)
                    t = re.sub(r"폴딩 버튼", " ", t)
                    t = re.sub(r"(PDF|XML|HTML)다운로드", " ", t)
                    t = re.sub(r"변경이력", " ", t)
                    t = re.sub(r"\s+", " ", t).strip()
                    return t or None
                if isinstance(data, dict) and data:
                    eff_raw = data.get("efcyQesitm") or data.get("EFCY_QESITM")
                    dos_raw = data.get("useMethodQesitm") or data.get("USE_METHOD_QESITM")
                    warn_raw = (data.get("atpnWarnQesitm") or data.get("ATPN_WARN_QESITM") or "") + ("\n" + data.get("atpnQesitm") if data.get("atpnQesitm") else "")
                    store_raw = data.get("depositMethodQesitm") or data.get("DEPOSIT_METHOD_QESITM")
                    eff_full = _clean(eff_raw) or eff_full
                    usage_full = _clean(dos_raw) or usage_full
                    warnings_full = _clean(warn_raw) or warnings_full
                    storage_full = _clean(store_raw) or storage_full
                if not (eff_full and usage_full and warnings_full and storage_full):
                    # Fallback: parse HTML and extract sections
                    html = r.text or ""
                    e2, d2, w2, s2 = _extract_sections_from_html(html)
                    eff_full = e2 or eff_full
                    usage_full = d2 or usage_full
                    warnings_full = w2 or warnings_full
                    storage_full = s2 or storage_full
                    # If efficacy/dosage still missing but page contains the generic marker, set it
                    try:
                        if not eff_full and re.search(r"id=\"_ee_doc\"[\s\S]{0,400}의약품 조제 또는 제조용", html):
                            eff_full = "의약품 조제 또는 제조용"
                        if not usage_full and re.search(r"id=\"_ud_doc\"[\s\S]{0,400}의약품 조제 또는 제조용", html):
                            usage_full = "의약품 조제 또는 제조용"
                    except Exception:
                        pass
                # Persist storage text for subsequent requests
                try:
                    if storage_full:
                        db.execute(
                            text(
                                """
                                INSERT INTO pill_summaries (pill_id, model_name, source, summary, created_at)
                                VALUES (:pid, 'mfds_storage', 'MFDS cache', :sum, now())
                                ON CONFLICT (pill_id, model_name) DO UPDATE SET summary=EXCLUDED.summary, created_at=now()
                                """
                            ),
                            {"pid": pill.id, "sum": storage_full},
                        )
                        db.commit()
                except Exception:
                    pass
        except Exception:
            storage_full = storage_full or None

    def split_lines(s: Optional[str], max_lines: int = 3) -> list[str]:
        if not s:
            return []
        txt = re.sub(r"\s+", " ", str(s)).strip()
        parts = re.split(r"[\n\r]+|[•▪・·]\s*|\s*-{1,2}\s+", txt)
        parts = [p.strip() for p in parts if p and p.strip()]
        if not parts:
            parts = re.split(r"(?<=[\.!?。])\s+", txt)
        return parts[:max_lines]

    inter_lines: list[str] = []
    try:
        pil_rows = db.execute(
            select(PillInteractionLocal).where(
                (PillInteractionLocal.pill_lo_id == pill.id) | (PillInteractionLocal.pill_hi_id == pill.id)
            )
        ).scalars().all()
        if pil_rows:
            ids = set()
            for r in pil_rows:
                other = r.pill_hi_id if r.pill_lo_id == pill.id else r.pill_lo_id
                if other != pill.id:
                    ids.add(other)
            if ids:
                names = db.execute(select(Pill.name).where(Pill.id.in_(list(ids))).order_by(Pill.name)).scalars().all()
                if names:
                    inter_lines = names[:3]
                    if len(names) > 3:
                        inter_lines[-1] = inter_lines[-1] + f" 외 {len(names)-2}건"
    except Exception:
        inter_lines = []

    # Final sanitize before splitting
    eff_full = _strip_artifacts(eff_full)
    usage_full = _strip_artifacts(usage_full)
    warnings_full = _sanitize_warnings_text(warnings_full)
    storage_full = _sanitize_storage_text(_strip_artifacts(storage_full))

    # De-duplicate: if warnings equals effect, drop warnings
    def _norm_txt(x: Optional[str]) -> Optional[str]:
        if not x:
            return None
        return re.sub(r"\s+", " ", str(x)).strip()
    if _norm_txt(eff_full) and _norm_txt(warnings_full) and _norm_txt(eff_full) == _norm_txt(warnings_full):
        warnings_full = None

    eff_lines = split_lines(eff_full)
    usage_lines = split_lines(usage_full)
    if _is_noinfo_marker(eff_full):
        eff_lines = ["설명 없음"]
    if _is_noinfo_marker(usage_full):
        usage_lines = ["설명 없음"]
    warn_lines = split_lines(warnings_full)
    # Remove any warnings lines that duplicate effect/usage lines
    if warn_lines:
        dup = set(eff_lines + usage_lines)
        warn_lines = [w for w in warn_lines if w not in dup]
    store_lines = split_lines(storage_full)

    return PillBriefResponse(
        query_code=code,
        pill_id=pill.id,
        name=pill.name,
        image_url=pill.image_url,
        effect_lines=eff_lines,
        usage_lines=usage_lines,
        interactions_lines=inter_lines,
        warnings_lines=warn_lines,
        storage_lines=store_lines,
    )


@router.get("/mini", response_model=PillMiniResponse)
def get_pill_mini(
    code: str = Query(..., description="Pill identification imprint or external_code (mini 3-line sections)"),
    db: Session = Depends(get_db),
):
    # Resolve pill similar to by-imprint
    q_norm = _norm_code(code)
    pill: Pill | None = None
    pill = db.scalar(select(Pill).where(Pill.imprint == code).order_by(Pill.name))
    if not pill:
        pill = db.scalar(select(Pill).where(Pill.external_code == code).order_by(Pill.name))
    if not pill and code:
        pill = db.scalar(
            select(Pill)
            .where(Pill.imprint.ilike(f"%{code}%"))
            .order_by(func.length(Pill.imprint).asc(), Pill.name)
        )
    if not pill and q_norm:
        try:
            row = db.execute(
                text(
                    "SELECT id FROM pills WHERE upper(regexp_replace(coalesce(imprint,''),'[^0-9A-Za-z]','', 'g')) = :n ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"
                ),
                {"n": q_norm},
            ).first()
            if row:
                pill = db.get(Pill, row[0])
        except Exception:
            pill = None
    if not pill:
        raise HTTPException(status_code=404, detail="Pill not found for given code")

    # Load summaries from DB cache first
    eff = dos = wrn = None
    try:
        extra = db.scalar(select(PillExtraInfo).where(PillExtraInfo.pill_id == pill.id))
        if extra:
            eff = _clean_drb_text(getattr(extra, "effect_summary_short", None) or getattr(extra, "effect_summary", None))
            dos = _clean_drb_text(getattr(extra, "dosage_summary_short", None) or getattr(extra, "dosage_summary", None))
            wrn = _clean_drb_text(getattr(extra, "warnings_summary_short", None) or getattr(extra, "warnings_summary", None))
    except Exception:
        pass

    # If missing, synchronously fetch MFDS cache by itemSeq and persist (same logic as /by-imprint)
    if not (eff and dos and wrn):
        try:
            item_seq = getattr(pill, "external_code", None)
            if item_seq and str(item_seq).isdigit():
                base = "https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetailCache"
                r = requests.get(base, params={"cacheSeq": str(item_seq)}, timeout=float(os.getenv("MFDS_CACHE_TIMEOUT", "8")))
                data = None
                try:
                    data = r.json()
                except Exception:
                    data = None
                if isinstance(data, dict) and data:
                    def g(obj: dict, k: str) -> Optional[str]:
                        return (obj.get(k) or obj.get(k.upper()) or None)
                    item = data
                    if not g(item, "efcyQesitm") and "body" in data:
                        body = data.get("body") or {}
                        items = body.get("items") if isinstance(body, dict) else None
                        if isinstance(items, dict):
                            item = items.get("item") or items
                        elif isinstance(items, list) and items:
                            item = items[0]
                        else:
                            item = {}
                    eff = eff or _strip_artifacts(g(item, "efcyQesitm"))
                    dos = dos or _strip_artifacts(g(item, "useMethodQesitm"))
                    wrn = wrn or _strip_artifacts(((g(item, "atpnWarnQesitm") or "") + ("\n" + g(item, "atpnQesitm") if g(item, "atpnQesitm") else "")))
                else:
                    html = r.text or ""
                    e2, d2, w2, _ = _extract_sections_from_html(html)
                    eff = eff or e2
                    dos = dos or d2
                    wrn = wrn or w2
                # De-duplicate identical effect/warnings
                if eff and wrn and re.sub(r"\s+", " ", eff).strip() == re.sub(r"\s+", " ", wrn).strip():
                    eff = None
                # persist shorts
                eff_s = _summarize(eff) if eff else None
                dos_s = _summarize(dos) if dos else None
                wrn_s = _summarize(wrn) if wrn else None
                try:
                    db.execute(
                        text(
                            """
                            INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at,
                                                         effect_summary_short, dosage_summary_short, warnings_summary_short)
                            VALUES (:pid, NULL, NULL, NULL, NULL, now(), :ef, :ds, :wr)
                            ON CONFLICT (pill_id) DO UPDATE SET
                              effect_summary_short = COALESCE(pill_extra_info.effect_summary_short, EXCLUDED.effect_summary_short),
                              dosage_summary_short = COALESCE(pill_extra_info.dosage_summary_short, EXCLUDED.dosage_summary_short),
                              warnings_summary_short = COALESCE(pill_extra_info.warnings_summary_short, EXCLUDED.warnings_summary_short),
                              updated_at = now()
                            """
                        ),
                        {"pid": pill.id, "ef": eff_s, "ds": dos_s, "wr": wrn_s},
                    )
                    db.commit()
                except Exception:
                    pass
        except Exception:
            pass

    def split_lines(s: Optional[str], max_lines: int = 3) -> list[str]:
        if not s:
            return []
        txt = re.sub(r"\s+", " ", str(s)).strip()
        parts = re.split(r"[\n\r]+|[•▪・·]\s*|\s*-{1,2}\s+", txt)
        parts = [p.strip() for p in parts if p and p.strip()]
        if not parts:
            parts = re.split(r"(?<=[\.!?。])\s+", txt)
        return parts[:max_lines]

    # Build 3-line sections with special-case for generic placeholder
    eff_lines = split_lines(eff)
    dos_lines = split_lines(dos)
    if _is_noinfo_marker(eff):
        eff_lines = ["설명 없음"]
    if _is_noinfo_marker(dos):
        dos_lines = ["설명 없음"]

    return PillMiniResponse(
        query_code=code,
        pill_id=pill.id,
        name=pill.name,
        image_url=pill.image_url,
        effect_lines=eff_lines,
        usage_lines=dos_lines,
        precautions_lines=split_lines(wrn),
    )
