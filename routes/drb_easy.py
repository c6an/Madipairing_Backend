import os
import re
from typing import Optional, List

import requests
from fastapi import APIRouter, HTTPException, Query, Depends
from sqlalchemy.orm import Session
from sqlalchemy import select, text
from db.database import get_db
from models.pill import Pill


router = APIRouter(prefix="/external", tags=["external"])


SERVICE_URL = "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService/getDrbEasyDrugList"


def _get_service_key() -> str:
    # Prefer env; fallback to provided sample if present
    key = (
        os.getenv("DATA_GO_SERVICE_KEY_DEC")
        or os.getenv("DATA_GO_SERVICE_KEY_ENC")
        or os.getenv("DATA_GO_SERVICE_KEY")
    )
    if not key:
        # You may optionally set your key here as a fallback, but env is recommended
        raise RuntimeError("DATA_GO_SERVICE_KEY_{DEC|ENC} is not set in environment")
    return key


_TAG_RE = re.compile(r"<[^>]+>")


def strip_tags(text: Optional[str]) -> str:
    if not text:
        return ""
    return _TAG_RE.sub(" ", text).replace("&nbsp;", " ").strip()


def first_sentence(text: str, max_len: int = 160) -> str:
    if not text:
        return ""
    # Split by common Korean sentence enders
    for sep in [". ", "다. ", "다.", ".", "요. "]:
        idx = text.find(sep)
        if idx != -1 and idx + len(sep) > 5:
            cand = text[: idx + len(sep)]
            return cand if len(cand) <= max_len else cand[: max_len - 1] + "…"
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def build_lines(item: dict) -> list[str]:
    # Field names from DrbEasyDrugInfoService
    name = item.get("itemName") or "알약"
    efcy = strip_tags(item.get("efcyQesitm"))  # 효능효과
    use = strip_tags(item.get("useMethodQesitm"))  # 용법용량
    warn = strip_tags(item.get("atpnWarnQesitm"))  # 경고
    atpn = strip_tags(item.get("atpnQesitm"))  # 주의사항
    intr = strip_tags(item.get("intrcQesitm"))  # 상호작용

    lines: list[str] = []
    if efcy:
        lines.append(f"효능: {first_sentence(efcy)}")
    if use:
        lines.append(f"사용법: {first_sentence(use)}")
    # Prefer 경고가 있으면 먼저, 없으면 일반 주의
    if warn:
        lines.append(f"경고: {first_sentence(warn)}")
    elif atpn:
        lines.append(f"주의: {first_sentence(atpn)}")
    if intr:
        lines.append(f"상호작용: {first_sentence(intr)}")
    # Ensure 4~5 lines by including 주의도 함께
    if len(lines) < 4 and atpn and not warn:
        lines.append(f"주의: {first_sentence(atpn)}")
    return lines[:5]


@router.get("/pill/summary")
def get_pill_summary(
    item_seq: Optional[str] = Query(default=None, description="MFDS 품목일련번호"),
    item_name: Optional[str] = Query(default=None, description="제품명(부분 일치 가능)"),
    code: Optional[str] = Query(default=None, description="Pill code: imprint or external_code"),
    db: Session = Depends(get_db),
):
    """
    Fetch Korean easy drug info (효능/사용법/주의/상호작용) via DrbEasyDrugInfoService
    and return a concise 4-5 line summary.
    """
    if not item_seq and not item_name and not code:
        raise HTTPException(status_code=400, detail="item_seq, item_name, code 중 하나는 필요합니다")

    # 1) DB 캐시 우선
    pid = None
    # Helper: split numeric itemSeq tokens (supports "123|456" etc.).
    def _numeric_tokens(s: Optional[str]) -> List[str]:
        if not s:
            return []
        parts = [p.strip() for p in re.split(r"[|,\s]+", str(s)) if p and p.strip()]
        return [p for p in parts if p.isdigit()]
    if code and not item_seq and not item_name:
        # Resolve pill by robust code matching (imprint/external_code)
        c = code.strip()
        try:
            row = db.execute(text("SELECT id FROM pills WHERE imprint=:c ORDER BY name LIMIT 1"), {"c": c}).first()
            pid = row[0] if row else None
            if not pid:
                row = db.execute(text("SELECT id FROM pills WHERE external_code=:c ORDER BY name LIMIT 1"), {"c": c}).first()
                pid = row[0] if row else None
            if not pid:
                row = db.execute(text(
                    "SELECT id FROM pills WHERE upper(regexp_replace(coalesce(imprint,''),'[^0-9A-Za-z]','', 'g')) = upper(regexp_replace(:c,'[^0-9A-Za-z]','', 'g')) ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"
                ), {"c": c}).first()
                pid = row[0] if row else None
            if not pid:
                row = db.execute(text("SELECT id FROM pills WHERE imprint ILIKE :c ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"), {"c": f"%{c}%"}).first()
                pid = row[0] if row else None
        except Exception:
            pid = None

    if item_seq:
        tokens = _numeric_tokens(item_seq)
        if tokens:
            try:
                # Prefer exact match by external_code; use first token
                tok = tokens[0]
                row = db.execute(text("SELECT id FROM pills WHERE external_code=:seq ORDER BY name LIMIT 1"), {"seq": tok}).first()
                pid = row[0] if row else None
            except Exception:
                pid = None
        else:
            # Resolve by imprint code when item_seq is non-numeric (e.g., 'S80')
            code = str(item_seq).strip()
            try:
                # 0) Exact imprint
                row = db.execute(text("SELECT id FROM pills WHERE imprint=:c ORDER BY name LIMIT 1"), {"c": code}).first()
                if row:
                    pid = row[0]
                if not pid:
                    # 1) Normalized equality (remove non-alnum on both sides)
                    row = db.execute(text(
                        "SELECT id FROM pills WHERE upper(regexp_replace(coalesce(imprint,''),'[^0-9A-Za-z]','', 'g')) = upper(regexp_replace(:c,'[^0-9A-Za-z]','', 'g')) ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"
                    ), {"c": code}).first()
                    if row:
                        pid = row[0]
                if not pid:
                    # 2) Contains match on imprint as a last resort (boundary not enforced here)
                    row = db.execute(text(
                        "SELECT id FROM pills WHERE imprint ILIKE :c ORDER BY length(coalesce(imprint,'')) ASC, name ASC LIMIT 1"
                    ), {"c": f"%{code}%"}).first()
                    if row:
                        pid = row[0]
            except Exception:
                pid = None
    if not pid and item_name:
        try:
            # 가장 단순한 부분일치(우선순위: 길이가 긴 이름 우선)
            pill_row = db.execute(text("SELECT id FROM pills WHERE name ILIKE :n ORDER BY length(name) DESC LIMIT 1"), {"n": f"%{item_name}%"}).first()
            if pill_row:
                pid = pill_row[0]
        except Exception:
            pid = None

    if pid:
        # pill_summaries 우선
        sum_row = db.execute(text("SELECT summary FROM pill_summaries WHERE pill_id=:pid ORDER BY created_at DESC LIMIT 1"), {"pid": pid}).first()
        if sum_row and sum_row[0]:
            # name, image도 채워서 반환
            meta = db.execute(text("SELECT name, image_url, external_code FROM pills WHERE id=:pid"), {"pid": pid}).first()
            lines = [ln.strip() for ln in str(sum_row[0]).split('\n') if ln.strip()]
            return {
                "itemSeq": meta[2] if meta else None,
                "itemName": meta[0] if meta else None,
                "image": meta[1] if meta else None,
                "lines": lines[:5],
                "source": "cache: pill_summaries",
            }

        # pill_extra_info의 short 필드로 구성
        short = db.execute(text("""
            SELECT effect_summary_short, dosage_summary_short, warnings_summary_short, name, image_url, external_code
            FROM pill_extra_info pei JOIN pills p ON p.id=pei.pill_id WHERE pei.pill_id=:pid
        """), {"pid": pid}).first()
        if short:
            ef, use, warn, name_db, img, seq_db = short
            lines = []
            if ef:
                lines.append(f"효능: {ef}")
            if use:
                lines.append(f"사용법: {use}")
            if warn:
                lines.append(f"주의: {warn}")
            if lines:
                return {
                    "itemSeq": seq_db,
                    "itemName": name_db,
                    "image": img,
                    "lines": lines[:5],
                    "source": "cache: pill_extra_info",
                }

    # 2) 캐시 없으면 외부 API 호출
    key = _get_service_key()
    # Try by itemSeq (normalized) first, then fallback to itemName
    def fetch(params: dict) -> dict:
        try:
            r = requests.get(SERVICE_URL, params=params, timeout=12)
        except requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"data.go.kr API 연결 실패: {e}")
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=f"외부 API 오류: {r.text[:200]}")
        try:
            return r.json()
        except Exception:
            raise HTTPException(status_code=502, detail="외부 API 응답이 JSON이 아닙니다")

    data = None
    if item_seq:
        # Try numeric itemSeq tokens; if none, try from DB external_code
        tokens = _numeric_tokens(item_seq)
        if not tokens and pid:
            try:
                ext = db.execute(text("SELECT external_code FROM pills WHERE id=:pid"), {"pid": pid}).scalar()
                if ext:
                    tokens = _numeric_tokens(ext)
            except Exception:
                pass
        found = False
        for tok in tokens:
            data = fetch({"serviceKey": key, "type": "json", "numOfRows": 10, "pageNo": 1, "itemSeq": tok})
            body = data.get("body", {}) if isinstance(data, dict) else {}
            items = body.get("items") if isinstance(body, dict) else None
            if items is None and isinstance(data, dict):
                items = data.get("items")
            if items:
                found = True
                break
        # If empty and we have a usable name, fallback to name search
        if not found and (item_name or pid):
            # Prefer DB name if we have pid
            if pid and not item_name:
                try:
                    item_name = db.execute(text("SELECT name FROM pills WHERE id=:pid"), {"pid": pid}).scalar()
                except Exception:
                    pass
            data = None

    if data is None:
        # Name-based query
        if not item_name and pid:
            try:
                item_name = db.execute(text("SELECT name FROM pills WHERE id=:pid"), {"pid": pid}).scalar()
            except Exception:
                item_name = None
        if not item_name:
            raise HTTPException(status_code=404, detail="해당 조건의 의약품 정보를 찾을 수 없습니다")
        data = fetch({"serviceKey": key, "type": "json", "numOfRows": 10, "pageNo": 1, "itemName": item_name})

    # parse items
    body = data.get("body", {}) if isinstance(data, dict) else {}
    items = body.get("items") if isinstance(body, dict) else None
    if items is None and isinstance(data, dict):
        items = data.get("items")
    if not items:
        raise HTTPException(status_code=404, detail="해당 조건의 의약품 정보를 찾을 수 없습니다")

    # Prefer exact itemSeq match if provided
    chosen = None
    if item_seq:
        for it in items:
            if str(it.get("itemSeq")) == str(item_seq):
                chosen = it
                break
    if not chosen:
        # Try to pick best match by normalized name if available
        def norm(s: str) -> str:
            return "".join(ch for ch in (s or "") if ch.isalnum()).lower()
        target = None
        if pid:
            try:
                target = db.execute(text("SELECT name FROM pills WHERE id=:pid"), {"pid": pid}).scalar()
            except Exception:
                target = item_name
        else:
            target = item_name
        chosen = None
        if target:
            tn = norm(target)
            for it in items:
                if norm(it.get("itemName")) == tn:
                    chosen = it
                    break
        if not chosen:
            chosen = items[0]

    lines = build_lines(chosen)
    name = chosen.get("itemName")
    seq = chosen.get("itemSeq")
    img = chosen.get("itemImage") or chosen.get("bigPrdtImg")

    # 3) 호출 결과를 DB에 지연 캐시(가능하면)
    try:
        # 매칭된 pill_id를 찾을 수 있으면 pill_summaries/pill_extra_info에 저장
        if not pid and (seq or name):
            if seq:
                pid = db.execute(text("SELECT id FROM pills WHERE external_code=:seq"), {"seq": str(seq)}).scalar()
            if not pid and name:
                pill_row = db.execute(text("SELECT id FROM pills WHERE name ILIKE :n ORDER BY length(name) DESC LIMIT 1"), {"n": f"%{name}%"}).first()
                if pill_row:
                    pid = pill_row[0]
        if pid:
            # pill_summaries upsert
            summary_txt = "\n".join(lines[:5]) if lines else None
            if summary_txt:
                db.execute(text("""
                    INSERT INTO pill_summaries (pill_id, model_name, source, summary, created_at)
                    VALUES (:pid, 'drb_easy', 'DrbEasyDrugInfoService', :sum, now())
                    ON CONFLICT (pill_id, model_name) DO UPDATE SET summary=EXCLUDED.summary, created_at=now()
                """), {"pid": pid, "sum": summary_txt})
            # pill_extra_info shorts
            # naive extraction from lines
            ef = next((ln.split(":",1)[1].strip() for ln in lines if ln.startswith("효능:")), None)
            us = next((ln.split(":",1)[1].strip() for ln in lines if ln.startswith("사용법:")), None)
            wr = next((ln.split(":",1)[1].strip() for ln in lines if ln.startswith("경고:")) , None) or \
                 next((ln.split(":",1)[1].strip() for ln in lines if ln.startswith("주의:")), None)
            db.execute(text("""
                INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at, effect_summary_short, dosage_summary_short, warnings_summary_short)
                VALUES (:pid, NULL, NULL, NULL, NULL, now(), :ef, :us, :wr)
                ON CONFLICT (pill_id) DO UPDATE SET
                  effect_summary_short=COALESCE(EXCLUDED.effect_summary_short, pill_extra_info.effect_summary_short),
                  dosage_summary_short=COALESCE(EXCLUDED.dosage_summary_short, pill_extra_info.dosage_summary_short),
                  warnings_summary_short=COALESCE(EXCLUDED.warnings_summary_short, pill_extra_info.warnings_summary_short),
                  updated_at=now()
            """), {"pid": pid, "ef": ef, "us": us, "wr": wr})
            db.commit()
    except Exception:
        pass

    return {
        "itemSeq": seq,
        "itemName": name,
        "image": img,
        "lines": lines,
        "source": "DrbEasyDrugInfoService",
    }
