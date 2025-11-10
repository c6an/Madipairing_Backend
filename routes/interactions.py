import os
from typing import List, Optional, Set, Dict, Tuple
import requests
import xmltodict
from fastapi import APIRouter, Depends, HTTPException, Query, Header
from sqlalchemy.orm import Session
from sqlalchemy import select, func, text
import re
from urllib.parse import unquote

from db.database import get_db
from models.pill import Pill, PillIngredient, Ingredient
from models.interaction import DrugInteractionLocal, PillInteractionLocal
from models.user_pill_box import UserPillBox
from schemas.interactions import (
    InteractionResponse,
    InteractionItem,
    NameInteractionResponse,
    AgainstUserResponse,
    UserConflictItem,
    PillConflictsResponse,
    PillConflictSummaryItem,
)


router = APIRouter(prefix="/interactions", tags=["interactions"])

RXNAV_BASE = os.getenv("RXNAV_BASE", "https://rxnav.nlm.nih.gov/REST")
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "5"))
DUR_BASE = os.getenv("DUR_INGR_BASE", "https://apis.data.go.kr/1471000/DURIrdntInfoService03")
DUR_KEY_RAW = os.getenv("DUR_SERVICE_KEY")
DUR_KEY = unquote(DUR_KEY_RAW) if DUR_KEY_RAW else None
DUR_ITEM_BASE = os.getenv("DUR_ITEM_BASE", "https://apis.data.go.kr/1471000/DURPrdlstInfoService03")
DUR_ITEM_KEY_RAW = os.getenv("DUR_ITEM_SERVICE_KEY") or os.getenv("DUR_SERVICE_KEY")
DUR_ITEM_KEY = unquote(DUR_ITEM_KEY_RAW) if DUR_ITEM_KEY_RAW else None
DUR_PAGES = int(os.getenv("DUR_MAX_PAGES", "20"))


def _norm_code(s: Optional[str]) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", (s or "").strip()).upper()


def _resolve_pill_by_code(db: Session, code: str) -> Optional[Pill]:
    # 0) Exact imprint/external_code
    pill = db.scalar(select(Pill).where(Pill.imprint == code).order_by(Pill.name))
    if not pill:
        pill = db.scalar(select(Pill).where(Pill.external_code == code).order_by(Pill.name))
    # 1) Normalized strict match (remove non-alnum both sides)
    if not pill:
        qn = _norm_code(code)
        if qn:
            try:
                row = db.execute(
                    text(
                        """
                        SELECT id FROM pills
                        WHERE upper(regexp_replace(coalesce(imprint,''), '[^0-9A-Za-z]', '', 'g')) = :norm
                        ORDER BY length(coalesce(imprint,'')) ASC, name ASC
                        LIMIT 1
                        """
                    ),
                    {"norm": qn},
                ).first()
                if row:
                    pill = db.get(Pill, row[0])
            except Exception:
                pill = None
    # 2) Do not use contains matching to avoid false positives (e.g., GUJU -> GUJUFCS)
    #    Also skip name-contains fallback for interactions to ensure precision.
    return pill

def _http_get_json(url: str, params: dict) -> dict | None:
    try:
        resp = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return None
        # Try JSON first
        try:
            return resp.json()
        except Exception:
            # Fallback to XML
            try:
                return xmltodict.parse(resp.text)
            except Exception:
                return None
    except Exception:
        return None


def get_rxcui_for_name(name: str) -> Optional[str]:
    # 1) Try exact/expanded name search
    data = _http_get_json(
        f"{RXNAV_BASE}/rxcui.json",
        {"name": name, "search": 1},
    )
    try:
        ids = data.get("idGroup", {}).get("rxnormId", [])
        if ids:
            return str(ids[0])
    except Exception:
        pass
    # 2) Fallback to approximate term
    data = _http_get_json(
        f"{RXNAV_BASE}/approximateTerm.json",
        {"term": name, "maxEntries": 1},
    )
    try:
        cand = data.get("approximateGroup", {}).get("candidate", [])
        if cand:
            return str(cand[0].get("rxcui"))
    except Exception:
        pass
    return None


def get_interaction_pairs(rxcuis: List[str]) -> list[dict]:
    # Call list endpoint once for all rxcuis
    data = _http_get_json(
        f"{RXNAV_BASE}/interaction/list.json",
        {"rxcuis": "+".join(sorted(set(rxcuis)))},
    )
    if not data:
        return []
    groups = data.get("fullInteractionTypeGroup", []) or []
    pairs = []
    for g in groups:
        types = g.get("fullInteractionType", []) or []
        for t in types:
            # t contains interactionPair list and minConcept item list
            pair_list = t.get("interactionPair", []) or []
            for p in pair_list:
                desc = p.get("description")
                sev = (p.get("severity") or "").lower() or None
                src = None
                try:
                    src = (
                        (p.get("interactionConcept") or [{}])[0]
                        .get("sourceConceptItem", {})
                        .get("source")
                    )
                except Exception:
                    src = None
                # involved rxcuis
                concepts = p.get("interactionConcept", [])
                if len(concepts) >= 2:
                    rxa = str(concepts[0].get("minConceptItem", {}).get("rxcui"))
                    rxb = str(concepts[1].get("minConceptItem", {}).get("rxcui"))
                else:
                    rxa = rxb = None
                pairs.append({
                    "rxcui_a": rxa,
                    "rxcui_b": rxb,
                    "description": desc,
                    "severity": sev,
                    "source": src,
                    "concepts": concepts,
                })
    return pairs


def _is_oral_pill(p: Pill) -> bool:
    """Best-effort filter to keep only oral solid dosage forms.

    Uses `p.form` primarily (loaded from DUR 제형코드명 when available),
    and falls back to checking the product name heuristically.
    """
    text = f"{getattr(p, 'form', '')} {getattr(p, 'name', '')}".lower()
    # Exclude obvious non-oral forms
    exclude_kw = [
        "주사", "주입", "용액", "시럽", "현탁", "점안", "점비", "연고", "크림", "겔", "패치", "흡입", "좌약",
        "injection", "solution", "syrup", "suspension", "ophthalmic", "cream", "ointment", "gel", "patch", "enema",
    ]
    if any(k in text for k in exclude_kw):
        return False
    include_kw = [
        "정", "필름코팅정", "당의정", "서방정", "캡슐", "경질캡슐", "연질캡슐", "과립", "분말", "정제",
        "tablet", "tab", "capsule", "granule", "powder",
    ]
    return any(k in text for k in include_kw)


def get_interaction_pairs_for_pair(rxa: str, rxb: str) -> list[dict]:
    """Fallback: query interactions for a single rxcui and filter for the other."""
    data = _http_get_json(
        f"{RXNAV_BASE}/interaction/interaction.json",
        {"rxcui": rxa},
    )
    if not data:
        return []
    items = []
    try:
        groups = data.get("interactionTypeGroup", []) or []
        for g in groups:
            types = g.get("interactionType", []) or []
            for t in types:
                pairs = t.get("interactionPair", []) or []
                for p in pairs:
                    concepts = p.get("interactionConcept", [])
                    # keep only if the pair involves rxb
                    rxcuis_in_pair = [
                        str(c.get("minConceptItem", {}).get("rxcui")) for c in concepts
                    ]
                    if rxb not in rxcuis_in_pair:
                        continue
                    desc = p.get("description")
                    sev = (p.get("severity") or "").lower() or None
                    src = None
                    try:
                        src = (
                            (p.get("interactionConcept") or [{}])[0]
                            .get("sourceConceptItem", {})
                            .get("source")
                        )
                    except Exception:
                        src = None
                    # determine the two rxcuis for consistency
                    if len(concepts) >= 2:
                        r1 = str(concepts[0].get("minConceptItem", {}).get("rxcui"))
                        r2 = str(concepts[1].get("minConceptItem", {}).get("rxcui"))
                    else:
                        r1 = rxa
                        r2 = rxb
                    items.append({
                        "rxcui_a": r1,
                        "rxcui_b": r2,
                        "description": desc,
                        "severity": sev,
                        "source": src,
                        "concepts": concepts,
                    })
    except Exception:
        return []
    return items


@router.get("/check-by-name", response_model=NameInteractionResponse)
def check_interactions_by_name(
    drug_a: str = Query(..., description="Drug or ingredient name (prefer English generic name)"),
    drug_b: str = Query(..., description="Drug or ingredient name (prefer English generic name)"),
    db: Session = Depends(get_db),
):
    # 0) Try local cache first with fuzzy matching (handles suffix variants like "염산염")
    def _norm(s: str) -> str:
        return "".join((s or "").split())
    def _base(s: str) -> str:
        import re
        t = re.sub(r"[\s\(\)\[\]]+", "", s or "")
        for suf in ["염산염", "염수화물", "수화물", "염"]:
            t = t.replace(suf, "")
        return t

    a_key = _norm(drug_a)
    b_key = _norm(drug_b)
    items_local: List[InteractionItem] = []
    if a_key and b_key:
        # ignore spaces for matching
        ra = func.replace(DrugInteractionLocal.ingredient_a_name, ' ', '')
        rb = func.replace(DrugInteractionLocal.ingredient_b_name, ' ', '')
        # query using current db session within route
        # we'll reuse DUR flow's severity ranking later
    
    def try_local(db: Session) -> Optional[NameInteractionResponse]:
        if not (a_key and b_key):
            return None
        ra = func.replace(DrugInteractionLocal.ingredient_a_name, ' ', '')
        rb = func.replace(DrugInteractionLocal.ingredient_b_name, ' ', '')
        a_keys = list({a_key, _base(drug_a)})
        b_keys = list({b_key, _base(drug_b)})
        cond = None
        for ak in a_keys:
            for bk in b_keys:
                c = (ra.ilike(f"%{ak}%") & rb.ilike(f"%{bk}%")) | (ra.ilike(f"%{bk}%") & rb.ilike(f"%{ak}%"))
                cond = c if cond is None else (cond | c)
        rows = db.execute(select(DrugInteractionLocal).where(cond)).scalars().all() if cond is not None else []
        if not rows:
            return None
        out_items: List[InteractionItem] = []
        sev_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        top = 0
        for r in rows:
            out_items.append(InteractionItem(
                ingredient_a=r.ingredient_a_name,
                ingredient_b=r.ingredient_b_name,
                description=r.description,
                severity=r.severity,
                source=r.source,
            ))
            top = max(top, sev_rank.get((r.severity or '').lower(), 0))
        inv = {v:k for k,v in sev_rank.items()}
        return NameInteractionResponse(drug_a=drug_a, drug_b=drug_b, rxcui_a=None, rxcui_b=None, interactions=out_items, highest_severity=inv.get(top))

    # Try local cache first; if found, return immediately
    local_hit = try_local(db)
    if local_hit and local_hit.interactions:
        return local_hit
    # Use only DUR API. If English provided, try to resolve to Korean name by scanning pages.
    def has_hangul(s: str) -> bool:
        return any('가' <= ch <= '힣' for ch in s)

    def _dur_fetch_page(page: int, rows: int = 100) -> dict | None:
        # Read key at call time to avoid stale env
        key_raw = os.getenv("DUR_SERVICE_KEY")
        key = unquote(key_raw) if key_raw else None
        if not key:
            return None
        params = {"serviceKey": key, "type": "json", "pageNo": page, "numOfRows": rows}
        return _http_get_json(f"{DUR_BASE}/getUsjntTabooInfoList02", params)

    def _extract_items(payload: dict) -> List[dict]:
        if not payload:
            return []
        # support xmltodict parsed or json
        body = None
        if isinstance(payload, dict) and "response" in payload:
            body = payload["response"].get("body")
        else:
            body = payload.get("body") if isinstance(payload, dict) else None
        if not body:
            return []
        items = body.get("items")
        if not items:
            return []
        if isinstance(items, dict):
            item = items.get("item")
            if item is None:
                return []
            if isinstance(item, list):
                return item
            return [item]
        return []

    def resolve_kor_name(name: str) -> Optional[str]:
        if has_hangul(name):
            return name
        # scan pages for a matching English ingredient name
        for p in range(1, DUR_PAGES + 1):
            data = _dur_fetch_page(p)
            items = _extract_items(data)
            for it in items:
                eng = (it.get("INGR_ENG_NAME") or "").strip()
                kor = (it.get("INGR_KOR_NAME") or "").strip()
                if eng and kor and eng.lower() == name.lower():
                    return kor
        return None

    kor_a = resolve_kor_name(drug_a)
    kor_b = resolve_kor_name(drug_b)
    if not kor_a or not kor_b:
        return NameInteractionResponse(drug_a=drug_a, drug_b=drug_b, rxcui_a=None, rxcui_b=None, interactions=[], highest_severity=None)

    # fetch pages filtering by kor_a by scanning and then filtering for kor_b
    items_total: List[dict] = []
    for p in range(1, DUR_PAGES + 1):
        data = _dur_fetch_page(p)
        items = _extract_items(data)
        if not items:
            continue
        for it in items:
            a_kor = (it.get("INGR_KOR_NAME") or "").strip()
            b_kor = (it.get("MIXTURE_INGR_KOR_NAME") or "").strip()
            if not a_kor or not b_kor:
                continue
            if a_kor == kor_a and b_kor == kor_b:
                items_total.append(it)
            # also consider symmetric order
            if a_kor == kor_b and b_kor == kor_a:
                items_total.append(it)

    out: List[InteractionItem] = []
    for it in items_total:
        out.append(
            InteractionItem(
                ingredient_a=kor_a,
                ingredient_b=kor_b,
                description=it.get("PROHBT_CONTENT"),
                severity="contraindicated",
                source="DUR",
            )
        )

    highest = "contraindicated" if out else None
    return NameInteractionResponse(drug_a=drug_a, drug_b=drug_b, rxcui_a=None, rxcui_b=None, interactions=out, highest_severity=highest)


def _pill_ingredient_names(db: Session, pill_id: int) -> List[str]:
    rows = db.execute(
        select(Ingredient.name)
        .join(PillIngredient, PillIngredient.ingredient_id == Ingredient.id)
        .where(PillIngredient.pill_id == pill_id)
    ).all()
    return [r[0] for r in rows]


def _local_interactions_for_names(db: Session, names_a: List[str], names_b: List[str]) -> Tuple[List[InteractionItem], Optional[str]]:
    items: List[InteractionItem] = []
    if not names_a or not names_b:
        return items, None
    # Fuzzy: ignore spaces and strip descriptors
    import re
    def base(s: str) -> str:
        t = re.sub(r"[\s\(\)\[\]]+", "", s or "")
        for suf in ["염산염", "염수화물", "수화물", "염", "고체분산체", "제피", "제피과립", "과립"]:
            t = t.replace(suf, "")
        return t
    a_keys = list({"".join(n.split()): None for n in names_a}.keys()) + list({base(n): None for n in names_a}.keys())
    b_keys = list({"".join(n.split()): None for n in names_b}.keys()) + list({base(n): None for n in names_b}.keys())
    ra = func.replace(DrugInteractionLocal.ingredient_a_name, ' ', '')
    rb = func.replace(DrugInteractionLocal.ingredient_b_name, ' ', '')
    cond = None
    for ak in a_keys:
        for bk in b_keys:
            c = (ra.ilike(f"%{ak}%") & rb.ilike(f"%{bk}%")) | (ra.ilike(f"%{bk}%") & rb.ilike(f"%{ak}%"))
            cond = c if cond is None else (cond | c)
    rows = db.execute(select(DrugInteractionLocal).where(cond)).scalars().all() if cond is not None else []
    for r in rows:
        items.append(
            InteractionItem(
                ingredient_a=r.ingredient_a_name,
                ingredient_b=r.ingredient_b_name,
                description=r.description,
                severity=r.severity,
                source=r.source,
            )
        )
    if items:
        severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        top = max((severity_rank.get(i.severity or "", 0) for i in items), default=0)
        inv = {v: k for k, v in severity_rank.items()}
        return items, inv.get(top)
    return items, None


@router.get("/check-against-user", response_model=AgainstUserResponse)
def check_against_user(
    code: str = Query(..., description="Pill code: imprint or external_code"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
):
    from auth.app_token import parse_access_token
    if not (authorization and authorization.startswith("Bearer ")):
        raise HTTPException(status_code=401, detail="Authorization required")
    user_id = parse_access_token(authorization.split(" ", 1)[1])
    # resolve query pill by robust code matching (handles 'GJ 분할선 LF' vs 'GJLF')
    pill = _resolve_pill_by_code(db, code)
    if not pill:
        raise HTTPException(status_code=404, detail="Pill not found for given code")

    # Build robust ingredient list for the query pill
    def derive_ingredients_for_pill(p: Pill) -> List[str]:
        names = _pill_ingredient_names(db, p.id)
        if names:
            return names
        # Fallback A: DUR MATERIAL_NAME by itemName
        try:
            if DUR_ITEM_KEY:
                def _extract_items(payload: dict) -> List[dict]:
                    if not payload:
                        return []
                    body = None
                    if isinstance(payload, dict) and "response" in payload:
                        body = payload["response"].get("body")
                    else:
                        body = payload.get("body") if isinstance(payload, dict) else None
                    if not body:
                        return []
                    items = body.get("items")
                    if not items:
                        return []
                    if isinstance(items, dict):
                        item = items.get("item")
                        if item is None:
                            return []
                        if isinstance(item, list):
                            return item
                        return [item]
                    if isinstance(items, list):
                        out: List[dict] = []
                        for e in items:
                            if isinstance(e, dict) and "item" in e and isinstance(e["item"], dict):
                                out.append(e["item"])  # unwrap
                            elif isinstance(e, dict):
                                out.append(e)
                        return out
                    return []

                def _norm(s: str) -> str:
                    return "".join(ch for ch in (s or "") if ch.isalnum()).lower()

                params = {"serviceKey": DUR_ITEM_KEY, "type": "json", "pageNo": 1, "numOfRows": 50, "itemName": p.name}
                data = _http_get_json(f"{DUR_ITEM_BASE}/getDurPrdlstInfoList03", params)
                items = _extract_items(data)
                nn = _norm(p.name)
                derived: List[str] = []
                for it in items:
                    iname = (it.get("ITEM_NAME") or it.get("itemName") or "").strip()
                    if not iname or _norm(iname) != nn:
                        continue
                    material = (it.get("MATERIAL_NAME") or it.get("material_name") or "").strip()
                    if not material:
                        continue
                    parts = [x.strip() for x in str(material).split('/') if x.strip()]
                    for part in parts:
                        if ',,' in part:
                            nm = part.split(',,', 1)[0].strip()
                            if nm:
                                derived.append(nm)
                if derived:
                    return list({n for n in derived if n})
        except Exception:
            pass
        # Fallback B: parse product name parentheses (e.g., '(이트라코나졸)')
        try:
            import re as _re
            inside = _re.findall(r"\(([^)]+)\)", p.name or "")
            cand: list[str] = []
            for seg in inside:
                for tok in _re.split(r"[\s,/|·]+", seg):
                    t = tok.strip()
                    if len(t) >= 2:
                        cand.append(t)
            # de-dup preserve order
            seen = set()
            out = [x for x in cand if not (x in seen or seen.add(x))]
            return out
        except Exception:
            return []

    q_names = derive_ingredients_for_pill(pill)

    # fetch user's pills
    user_pills = db.execute(
        select(UserPillBox, Pill).join(Pill, Pill.id == UserPillBox.pill_id).where(UserPillBox.user_id == user_id)
    ).all()
    # keep only oral pills in user box
    user_pills = [(upb, upill) for (upb, upill) in user_pills if _is_oral_pill(upill)]

    conflicts: List[UserConflictItem] = []
    for upb, upill in user_pills:
        up_names = derive_ingredients_for_pill(upill)
        items, highest = _local_interactions_for_names(db, q_names, up_names)
        if items:
            conflicts.append(
                UserConflictItem(
                    user_pill_id=upb.id,
                    pill_id=upill.id,
                    pill_name=upill.name,
                    interactions=items,
                    highest_severity=highest,
                )
            )
    # Compute overall highest severity across conflicts and can_add decision
    severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
    top = 0
    for c in conflicts:
        if c.highest_severity:
            top = max(top, severity_rank.get((c.highest_severity or '').lower(), 0))
        else:
            # fallback from individual interaction items if highest missing
            for it in c.interactions:
                top = max(top, severity_rank.get((it.severity or '').lower(), 0))
    inv = {v: k for k, v in severity_rank.items()}
    highest = inv.get(top)
    can_add = not (highest == "contraindicated")

    return AgainstUserResponse(
        query_pill_id=pill.id,
        query_pill_name=pill.name,
        conflicts=conflicts,
        highest_severity=highest,
        can_add=can_add,
    )


@router.get("/for-pill", response_model=PillConflictsResponse)
def contraindicated_pills_for_query(
    code: str = Query(..., description="Pill code: imprint or external_code"),
    db: Session = Depends(get_db),
):
    # Resolve query pill (robust matching like /pills/by-imprint)
    pill = _resolve_pill_by_code(db, code)
    if not pill:
        raise HTTPException(status_code=404, detail="Pill not found for given code")
    # Ingredient-based conflicts only (no product-level cache)
    q_names = _pill_ingredient_names(db, pill.id)
    if not q_names and DUR_ITEM_KEY:
        # Fallback: derive ingredients from DUR product list API using MATERIAL_NAME
        def _extract_items(payload: dict) -> List[dict]:
            if not payload:
                return []
            body = None
            if isinstance(payload, dict) and "response" in payload:
                body = payload["response"].get("body")
            else:
                body = payload.get("body") if isinstance(payload, dict) else None
            if not body:
                return []
            items = body.get("items")
            if not items:
                return []
            if isinstance(items, dict):
                item = items.get("item")
                if item is None:
                    return []
                if isinstance(item, list):
                    return item
                return [item]
            if isinstance(items, list):
                out: List[dict] = []
                for e in items:
                    if isinstance(e, dict) and "item" in e and isinstance(e["item"], dict):
                        out.append(e["item"])
                    elif isinstance(e, dict):
                        out.append(e)
                return out
            return []

        def _norm(s: str) -> str:
            return "".join(ch for ch in (s or "") if ch.isalnum()).lower()

        params = {"serviceKey": DUR_ITEM_KEY, "type": "json", "pageNo": 1, "numOfRows": 50, "itemName": pill.name}
        data = _http_get_json(f"{DUR_ITEM_BASE}/getDurPrdlstInfoList03", params)
        items = _extract_items(data)
        name_norm = _norm(pill.name)
        derived: List[str] = []
        for it in items:
            iname = (it.get("ITEM_NAME") or "").strip()
            if not iname or _norm(iname) != name_norm:
                continue
            material = (it.get("MATERIAL_NAME") or "").strip()
            if not material:
                continue
            parts = [p.strip() for p in str(material).split('/') if p.strip()]
            for part in parts:
                if ',,' in part:
                    name = part.split(',,', 1)[0].strip()
                    if name:
                        derived.append(name)
        q_names = list({n for n in derived if n})

    # Fallback: extract probable ingredient tokens from product name (e.g., '(이트라코나졸)')
    if not q_names:
        try:
            import re as _re
            inside = _re.findall(r"\(([^)]+)\)", pill.name or "")
            cand: list[str] = []
            for seg in inside:
                # split by common delimiters
                for tok in _re.split(r"[\s,/|·]+", seg):
                    t = tok.strip()
                    if len(t) >= 2:
                        cand.append(t)
            # de-dup while preserving order
            seen = set()
            q_names = [x for x in cand if not (x in seen or seen.add(x))]
        except Exception:
            q_names = q_names or []

    # Find local interactions where either side matches any q_names (fuzzy match: ignore spaces, strip descriptors)
    def _base_ing(s: str) -> str:
        import re
        t = re.sub(r"[\s\(\)\[\]]+", "", s or "")
        for suf in ["염산염", "염수화물", "수화물", "염", "고체분산체", "제피", "제피과립", "과립"]:
            t = t.replace(suf, "")
        return t

    ra = func.replace(DrugInteractionLocal.ingredient_a_name, ' ', '')
    rb = func.replace(DrugInteractionLocal.ingredient_b_name, ' ', '')
    keys = []
    for n in q_names:
        if not n:
            continue
        keys.append("".join(n.split()))
        keys.append(_base_ing(n))
    keys = list({k for k in keys if k})
    cond = None
    for k in keys:
        c = (ra.ilike(f"%{k}%") | rb.ilike(f"%{k}%"))
        cond = c if cond is None else (cond | c)
    rows = db.execute(select(DrugInteractionLocal).where(cond)).scalars().all() if cond is not None else []
    if not rows:
        return PillConflictsResponse(query_pill_id=pill.id, query_pill_name=pill.name, conflicts=[], ingredient_conflicts=[], highest_severity=None)

    # Map counterpart ingredient -> list of InteractionItem
    counterpart_to_items: Dict[str, List[InteractionItem]] = {}
    def _match_key(name: str) -> bool:
        import re
        base = re.sub(r"[\s\(\)\[\]]+", "", name or "")
        for suf in ["염산염", "염수화물", "수화물", "염", "고체분산체", "제피", "제피과립", "과립"]:
            base = base.replace(suf, "")
        return any(base.lower() in (k or '').lower() or (k or '').lower() in base.lower() for k in keys)
    for r in rows:
        a_hit = _match_key(r.ingredient_a_name)
        b_hit = _match_key(r.ingredient_b_name)
        if a_hit and not b_hit:
            counterpart = r.ingredient_b_name
            ia, ib = r.ingredient_a_name, r.ingredient_b_name
        elif b_hit and not a_hit:
            counterpart = r.ingredient_a_name
            ia, ib = r.ingredient_a_name, r.ingredient_b_name
        elif a_hit and b_hit:
            # both sides match similar keys; skip to avoid self-pair
            continue
        else:
            # neither matched confidently; skip
            continue
        counterpart_to_items.setdefault(counterpart, []).append(
            InteractionItem(
                ingredient_a=ia,
                ingredient_b=ib,
                description=r.description,
                severity=r.severity,
                source=r.source,
            )
        )

    counterparts = list(counterpart_to_items.keys())
    if not counterparts:
        return PillConflictsResponse(query_pill_id=pill.id, query_pill_name=pill.name, conflicts=[])

    # Find pills containing any counterpart ingredient name
    ing_rows = db.execute(select(Ingredient).where(Ingredient.name.in_(counterparts))).scalars().all()
    pill_rows = []
    ing_name_by_id = {}
    if ing_rows:
        ing_ids = [i.id for i in ing_rows]
        ing_name_by_id = {i.id: i.name for i in ing_rows}
        pill_rows = db.execute(
            select(Pill, PillIngredient).join(PillIngredient, PillIngredient.pill_id == Pill.id).where(PillIngredient.ingredient_id.in_(ing_ids))
        ).all()
    # If we found pills by ingredient mapping, build conflicts from them
    if pill_rows:
        conflicts_map: Dict[int, PillConflictSummaryItem] = {}
        severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        for p_row, pi in pill_rows:
            if p_row.id == pill.id or not _is_oral_pill(p_row):
                continue
            ing_name = ing_name_by_id.get(pi.ingredient_id)
            items = counterpart_to_items.get(ing_name, []) if ing_name else []
            if not items:
                continue
            entry = conflicts_map.get(p_row.id)
            if not entry:
                entry = PillConflictSummaryItem(pill_id=p_row.id, pill_name=p_row.name, interactions=[], highest_severity=None)
                conflicts_map[p_row.id] = entry
            entry.interactions.extend(items)
            top = max([severity_rank.get(i.severity or "", 0) for i in entry.interactions] or [0])
            inv = {v: k for k, v in severity_rank.items()}
            entry.highest_severity = inv.get(top)
        if conflicts_map:
            conflicts = list(conflicts_map.values())
            return PillConflictsResponse(query_pill_id=pill.id, query_pill_name=pill.name, conflicts=conflicts)
    # Fallback A: if we have no mapped pills via ingredients, try name contains search
    if not pill_rows:
        like_conflicts: Dict[int, PillConflictSummaryItem] = {}
        severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        for cname, items in counterpart_to_items.items():
            candidates = db.execute(
                select(Pill).where(Pill.name.ilike(f"%{cname}%"))
            ).scalars().all()
            candidates = [cp for cp in candidates if _is_oral_pill(cp)]
            for cp in candidates:
                if cp.id == pill.id:
                    continue
                entry = like_conflicts.get(cp.id)
                if not entry:
                    entry = PillConflictSummaryItem(pill_id=cp.id, pill_name=cp.name, interactions=[], highest_severity=None)
                    like_conflicts[cp.id] = entry
                entry.interactions.extend(items)
                top = max([severity_rank.get(i.severity or "", 0) for i in entry.interactions] or [0])
                inv = {v: k for k, v in severity_rank.items()}
                entry.highest_severity = inv.get(top)
        conflicts_like = list(like_conflicts.values())
        if conflicts_like:
            return PillConflictsResponse(query_pill_id=pill.id, query_pill_name=pill.name, conflicts=conflicts_like)

    # Fallback B: Use DUR product interaction API directly by ITEM_NAME
    def _http_get(url: str, params: dict) -> dict | None:
        try:
            r = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
            if r.status_code != 200:
                return None
            try:
                return r.json()
            except Exception:
                try:
                    return xmltodict.parse(r.text)
                except Exception:
                    return None
        except Exception:
            return None

    def _extract_items(payload: dict) -> List[dict]:
        if not payload:
            return []
        body = None
        if isinstance(payload, dict) and "response" in payload:
            body = payload["response"].get("body")
        else:
            body = payload.get("body") if isinstance(payload, dict) else None
        if not body:
            return []
        items = body.get("items")
        if not items:
            return []
        if isinstance(items, dict):
            item = items.get("item")
            if item is None:
                return []
            if isinstance(item, list):
                return item
            return [item]
        if isinstance(items, list):
            out: List[dict] = []
            for e in items:
                if isinstance(e, dict) and "item" in e and isinstance(e["item"], dict):
                    out.append(e["item"])
                elif isinstance(e, dict):
                    out.append(e)
            return out
        return []

    def _norm(s: str) -> str:
        return "".join(ch for ch in (s or "") if ch.isalnum()).lower()

    def _tokens(s: str) -> List[str]:
        import re
        return [t for t in re.split(r"[^0-9A-Za-z가-힣]+", s or "") if len(t) >= 2]

    if DUR_ITEM_KEY:
        params = {
            "serviceKey": DUR_ITEM_KEY,
            "type": "json",
            "pageNo": 1,
            "numOfRows": 200,
            "itemName": pill.name,
        }
        data = _http_get(f"{DUR_ITEM_BASE}/getUsjntTabooInfoList03", params)
        itms = _extract_items(data)
        # Build map: mixture item name -> interaction items (use DUR-provided ingredient names where available)
        mix_map: Dict[str, List[InteractionItem]] = {}
        for it in itms:
            if (it.get("TYPE_NAME") or "") != "병용금기":
                continue
            mix_name = (it.get("MIXTURE_ITEM_NAME") or it.get("ITEM_NAME") or "").strip()
            if not mix_name:
                continue
            ia = (it.get("INGR_NAME") or it.get("INGR_KOR_NAME") or it.get("INGR_ENG_NAME") or "").strip()
            ib = (it.get("MIXTURE_INGR_KOR_NAME") or it.get("MIXTURE_INGR_ENG_NAME") or "").strip()
            desc = it.get("PROHBT_CONTENT")
            mix_map.setdefault(mix_name, []).append(
                InteractionItem(
                    ingredient_a=ia or "",
                    ingredient_b=ib or "",
                    description=desc,
                    severity="contraindicated",
                    source="DUR",
                )
            )
        # Map mixture product names to our pills
        conflicts_map: Dict[int, PillConflictSummaryItem] = {}
        severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        for mix_name, items in mix_map.items():
            # exact by normalized name
            tgt = db.scalar(select(Pill).where(func.lower(func.regexp_replace(Pill.name, "[^0-9A-Za-z가-힣]", "", "g")) == _norm(mix_name)))
            cands: List[Pill] = []
            if tgt:
                cands = [tgt]
            else:
                toks = _tokens(mix_name)
                if toks:
                    # fallback: ILIKE match for first few tokens
                    cond = None
                    for t in toks[:3]:
                        c = Pill.name.ilike(f"%{t}%")
                        cond = c if cond is None else (cond & c)
                    if cond is not None:
                        cands = db.execute(select(Pill).where(cond)).scalars().all()
            # keep only oral pills
            cands = [cp for cp in cands if _is_oral_pill(cp)]
            for cp in cands:
                if cp.id == pill.id:
                    continue
                entry = conflicts_map.get(cp.id)
                if not entry:
                    entry = PillConflictSummaryItem(pill_id=cp.id, pill_name=cp.name, interactions=[], highest_severity=None)
                    conflicts_map[cp.id] = entry
                entry.interactions.extend(items)
                top = max([severity_rank.get(i.severity or "", 0) for i in entry.interactions] or [0])
                inv = {v: k for k, v in severity_rank.items()}
                entry.highest_severity = inv.get(top)

        if conflicts_map:
            # Also include ingredient-level summary
            ing_items: List[InteractionItem] = []
            sev_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
            top = 0
            for items in counterpart_to_items.values():
                for it in items:
                    ing_items.append(it)
                    top = max(top, sev_rank.get((it.severity or '').lower(), 0))
            inv = {v: k for k, v in sev_rank.items()}
            highest = inv.get(top)
            return PillConflictsResponse(
                query_pill_id=pill.id,
                query_pill_name=pill.name,
                conflicts=list(conflicts_map.values()),
                ingredient_conflicts=ing_items,
                highest_severity=highest,
            )

    # No mapped product conflicts; return ingredient-level summary
    ing_items: List[InteractionItem] = []
    sev_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
    top = 0
    for items in counterpart_to_items.values():
        for it in items:
            ing_items.append(it)
            top = max(top, sev_rank.get((it.severity or '').lower(), 0))
    inv = {v: k for k, v in sev_rank.items()}
    highest = inv.get(top)
    return PillConflictsResponse(query_pill_id=pill.id, query_pill_name=pill.name, conflicts=[], ingredient_conflicts=ing_items, highest_severity=highest)


@router.get("/check", response_model=InteractionResponse)
def check_interactions(
    pill_a_id: int = Query(...),
    pill_b_id: int = Query(...),
    db: Session = Depends(get_db),
):
    # Lookup pills
    pill_a = db.get(Pill, pill_a_id)
    pill_b = db.get(Pill, pill_b_id)
    if not pill_a or not pill_b:
        raise HTTPException(status_code=404, detail="Pill not found")

    # Collect ingredient names
    def ingredient_names(pill_id: int) -> List[str]:
        rows = db.execute(
            select(Ingredient.name)
            .join(PillIngredient, PillIngredient.ingredient_id == Ingredient.id)
            .where(PillIngredient.pill_id == pill_id)
        ).all()
        names = [r[0] for r in rows]
        # Fallback: use pill name if no ingredients
        return names or [db.get(Pill, pill_id).name]

    names_a = ingredient_names(pill_a_id)
    names_b = ingredient_names(pill_b_id)

    # First, try local interactions (DUR/KIDS caches) by ingredient names
    local_items: List[InteractionItem] = []
    if names_a and names_b:
        # Normalize pairs and query both orders
        names_a_norm = [n.strip() for n in names_a if n]
        names_b_norm = [n.strip() for n in names_b if n]
        if names_a_norm and names_b_norm:
            rows = db.execute(
                select(DrugInteractionLocal)
                .where(
                    ((DrugInteractionLocal.ingredient_a_name.in_(names_a_norm)) & (DrugInteractionLocal.ingredient_b_name.in_(names_b_norm)))
                    | ((DrugInteractionLocal.ingredient_a_name.in_(names_b_norm)) & (DrugInteractionLocal.ingredient_b_name.in_(names_a_norm)))
                )
            ).scalars().all()
            for r in rows:
                local_items.append(
                    InteractionItem(
                        ingredient_a=r.ingredient_a_name,
                        ingredient_b=r.ingredient_b_name,
                        description=r.description,
                        severity=r.severity,
                        source=r.source,
                    )
                )

    if local_items:
        severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
        highest = None
        if local_items:
            top = max((severity_rank.get(i.severity or "", 0) for i in local_items), default=0)
            if top:
                inv = {v: k for k, v in severity_rank.items()}
                highest = inv.get(top)
        return InteractionResponse(pill_a_id=pill_a_id, pill_b_id=pill_b_id, interactions=local_items, highest_severity=highest)

    # Map names -> RxCUI (fallback to RxNav)
    rxcui_map_a: Dict[str, Optional[str]] = {n: get_rxcui_for_name(n) for n in names_a}
    rxcui_map_b: Dict[str, Optional[str]] = {n: get_rxcui_for_name(n) for n in names_b}

    rxcuis = [c for c in list(rxcui_map_a.values()) + list(rxcui_map_b.values()) if c]
    if not rxcuis:
        return InteractionResponse(pill_a_id=pill_a_id, pill_b_id=pill_b_id, interactions=[], highest_severity=None)

    # Query interactions once for the union set
    pairs = get_interaction_pairs(rxcuis)

    # Filter to only pairs that involve one from A and one from B
    set_a = set([c for c in rxcui_map_a.values() if c])
    set_b = set([c for c in rxcui_map_b.values() if c])

    items: List[InteractionItem] = []
    severity_rank = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}
    top_rank = 0

    for p in pairs:
        ra = p.get("rxcui_a")
        rb = p.get("rxcui_b")
        if not ra or not rb:
            continue
        cond = (ra in set_a and rb in set_b) or (ra in set_b and rb in set_a)
        if not cond:
            continue
        # Try to map back to ingredient names
        name_a = next((n for n, r in rxcui_map_a.items() if r == ra), next((n for n, r in rxcui_map_b.items() if r == ra), ra))
        name_b = next((n for n, r in rxcui_map_b.items() if r == rb), next((n for n, r in rxcui_map_a.items() if r == rb), rb))

        sev = p.get("severity")
        rank = severity_rank.get(sev or "", 0)
        if rank > top_rank:
            top_rank = rank

        items.append(
            InteractionItem(
                ingredient_a=str(name_a),
                ingredient_b=str(name_b),
                rxcui_a=str(ra),
                rxcui_b=str(rb),
                description=p.get("description"),
                severity=sev,
                source=p.get("source"),
            )
        )

    highest = None
    if top_rank:
        inv = {v: k for k, v in severity_rank.items()}
        highest = inv.get(top_rank)

    return InteractionResponse(
        pill_a_id=pill_a_id,
        pill_b_id=pill_b_id,
        interactions=items,
        highest_severity=highest,
    )
