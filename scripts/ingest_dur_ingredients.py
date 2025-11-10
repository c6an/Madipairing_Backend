#!/usr/bin/env python3
"""
Ingest pill ingredients into DB using MFDS DUR Product List API.

For each pill (from `pills` table), query DUR `getDurPrdlstInfoList03` by
itemName (or itemSeq if available), parse MATERIAL_NAME, and upsert into
`ingredients` and `pill_ingredients`.

Env:
  - DATABASE_URL=postgresql+psycopg://USER:PASS@HOST:PORT/DB
  - DUR_ITEM_SERVICE_KEY (or DUR_SERVICE_KEY)

Usage examples:
  python scripts/ingest_dur_ingredients.py --limit 2000 --only-missing
  python scripts/ingest_dur_ingredients.py --start 0 --limit 24000 --sleep 0.4

Notes:
  - Heuristic parser for MATERIAL_NAME supports forms like "성분명,,650mg" and
    "성분명 650 mg" separated by '/'. It keeps best-effort value/unit.
  - Rate-limit via --sleep to respect API quota.
"""

from __future__ import annotations

import argparse
import os
import re
import time
from typing import Iterable, Optional, Tuple, List

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from dotenv import load_dotenv


load_dotenv()

DUR_BASE = os.getenv("DUR_ITEM_BASE", "https://apis.data.go.kr/1471000/DURPrdlstInfoService03")
DUR_ENDPOINT = f"{DUR_BASE}/getDurPrdlstInfoList03"


def get_db_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set")
    return url


def get_dur_key() -> str:
    key = os.getenv("DUR_ITEM_SERVICE_KEY") or os.getenv("DUR_SERVICE_KEY")
    if not key:
        raise SystemExit("DUR_ITEM_SERVICE_KEY (or DUR_SERVICE_KEY) not set")
    return key


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ingest ingredients from DUR MATERIAL_NAME")
    # Per-pill scan mode (default)
    p.add_argument("--start", type=int, default=0, help="Start offset for pills table scan")
    p.add_argument("--limit", type=int, default=None, help="Max pills to process in scan mode")
    p.add_argument("--sleep", type=float, default=0.35, help="Sleep seconds between requests (per-pill or per-page)")
    p.add_argument("--only-missing", action="store_true", help="Process only pills without any ingredients")
    # Page scan mode (faster): fetch DUR pages and map to local pills
    p.add_argument("--page-scan", action="store_true", help="Use DUR page scan instead of per-pill queries (faster)")
    p.add_argument("--start-page", type=int, default=1, help="Start page for DUR scan mode")
    p.add_argument("--max-pages", type=int, default=50, help="Max pages to fetch in DUR scan mode")
    p.add_argument("--page-size", type=int, default=100, help="Rows per page for DUR scan mode (API allows up to ~100)")
    return p.parse_args(argv)


def _http_get_json(url: str, params: dict, timeout: float = 10.0) -> dict | None:
    try:
        r = requests.get(url, params=params, timeout=timeout)
        if r.status_code != 200:
            return None
        try:
            return r.json()
        except Exception:
            return None
    except Exception:
        return None


def _extract_items(payload: dict | None) -> List[dict]:
    if not payload or not isinstance(payload, dict):
        return []
    body = payload.get("body")
    if not body:
        # sometimes wrapped: {response:{body:{...}}}
        resp = payload.get("response") if isinstance(payload, dict) else None
        if isinstance(resp, dict):
            body = resp.get("body")
    if not isinstance(body, dict):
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


_NUM_UNIT = re.compile(r"(?P<val>\d+(?:[\.,]\d+)?)\s*(?P<unit>mcg|mg|g|kg|ml|l|iu|%|ug)?", re.IGNORECASE)


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isalnum()).lower()


def parse_material_name(material: str) -> List[Tuple[str, Optional[float], Optional[str]]]:
    out: List[Tuple[str, Optional[float], Optional[str]]] = []
    if not material:
        return out
    parts = [p.strip() for p in str(material).split('/') if p and p.strip()]
    for part in parts:
        name = None
        sval: Optional[float] = None
        sunit: Optional[str] = None
        s = part.strip()
        if ',,' in s:
            name = s.split(',,', 1)[0].strip()
            rest = s.split(',,', 1)[1].strip()
        else:
            # try split by two spaces between name and amount
            tokens = s.split()
            # heuristic: name is non-numeric prefix
            split_at = 0
            for i, t in enumerate(tokens):
                if re.search(r"\d", t):
                    split_at = i
                    break
            if split_at > 0:
                name = " ".join(tokens[:split_at]).strip()
                rest = " ".join(tokens[split_at:]).strip()
            else:
                name = s
                rest = ""

        if rest:
            m = _NUM_UNIT.search(rest)
            if m:
                try:
                    sval = float(m.group('val').replace(',', '.'))
                except Exception:
                    sval = None
                u = m.group('unit')
                sunit = (u.lower() if u else None)
        if name:
            out.append((name, sval, sunit))
    return out


def upsert_ing(session: Session, pill_id: int, name: str, sval: Optional[float], sunit: Optional[str]) -> None:
    # upsert ingredient
    ing_id = session.execute(text("SELECT id FROM ingredients WHERE name=:n"), {"n": name}).scalar()
    if not ing_id:
        ing_id = session.execute(text("INSERT INTO ingredients(name) VALUES(:n) RETURNING id"), {"n": name}).scalar()
    session.execute(
        text(
            """
            INSERT INTO pill_ingredients (pill_id, ingredient_id, strength_value, strength_unit)
            VALUES (:pid, :iid, :sv, :su)
            ON CONFLICT (pill_id, ingredient_id) DO UPDATE SET
              strength_value = COALESCE(EXCLUDED.strength_value, pill_ingredients.strength_value),
              strength_unit = COALESCE(EXCLUDED.strength_unit, pill_ingredients.strength_unit)
            """
        ),
        {"pid": pill_id, "iid": ing_id, "sv": sval, "su": sunit},
    )


def main() -> int:
    args = parse_args()
    engine = create_engine(get_db_url(), pool_pre_ping=True)
    key = get_dur_key()

    def ingest_per_pill() -> None:
        nonlocal key
        with Session(engine) as session:
            # select pills window
            if args.only_missing:
                rows = session.execute(
                    text(
                        """
                        SELECT p.id, p.name, p.external_code
                        FROM pills p
                        WHERE NOT EXISTS (
                          SELECT 1 FROM pill_ingredients pi WHERE pi.pill_id = p.id
                        )
                        ORDER BY p.id OFFSET :off LIMIT :lim
                        """
                    ),
                    {"off": args.start, "lim": args.limit or 10**9},
                ).all()
            else:
                rows = session.execute(
                    text(
                        "SELECT id, name, external_code FROM pills ORDER BY id OFFSET :off LIMIT :lim"
                    ),
                    {"off": args.start, "lim": args.limit or 10**9},
                ).all()

            total = len(rows)
            processed = 0
            updated = 0

            for pid, name, ext in rows:
                processed += 1
                try:
                    params = {"serviceKey": key, "type": "json", "pageNo": 1, "numOfRows": 30, "itemName": name}
                    data = _http_get_json(DUR_ENDPOINT, params)
                    items = _extract_items(data)
                    chosen = None
                    if items:
                        nn = _norm(name)
                        for it in items:
                            nm = (it.get("ITEM_NAME") or it.get("itemName") or "").strip()
                            if _norm(nm) == nn:
                                chosen = it
                                break
                        if not chosen:
                            chosen = items[0]
                    if not chosen and ext:
                        params2 = {"serviceKey": key, "type": "json", "pageNo": 1, "numOfRows": 10, "itemSeq": str(ext)}
                        data2 = _http_get_json(DUR_ENDPOINT, params2)
                        items2 = _extract_items(data2)
                        if items2:
                            chosen = items2[0]

                    if not chosen:
                        continue

                    material = (chosen.get("MATERIAL_NAME") or chosen.get("material_name") or "").strip()
                    entries = parse_material_name(material)
                    if not entries:
                        continue
                    for nm, sv, su in entries:
                        upsert_ing(session, int(pid), nm, sv, su)
                    session.commit()
                    updated += 1
                except Exception:
                    session.rollback()
                if args.sleep:
                    time.sleep(args.sleep)

            print(f"[done] processed={processed}/{total} updated={updated}")

    def ingest_by_pages() -> None:
        nonlocal key
        with Session(engine) as session:
            # Build indices for fast match
            if args.only_missing:
                pill_rows = session.execute(
                    text(
                        """
                        SELECT p.id, p.name, p.external_code
                        FROM pills p
                        WHERE NOT EXISTS (SELECT 1 FROM pill_ingredients pi WHERE pi.pill_id=p.id)
                        """
                    )
                ).all()
            else:
                pill_rows = session.execute(text("SELECT id, name, external_code FROM pills")).all()

            by_name: dict[str, List[int]] = {}
            by_seq: dict[str, int] = {}
            for pid, name, ext in pill_rows:
                if ext:
                    by_seq[str(ext)] = int(pid)
                nn = _norm(name or "")
                if nn:
                    by_name.setdefault(nn, []).append(int(pid))

            updated = 0
            processed_pages = 0

            for page in range(args.start_page, args.start_page + args.max_pages):
                params = {"serviceKey": key, "type": "json", "pageNo": page, "numOfRows": args.page_size}
                data = _http_get_json(DUR_ENDPOINT, params)
                items = _extract_items(data)
                if not items:
                    break
                processed_pages += 1
                for it in items:
                    try:
                        seq = (it.get("ITEM_SEQ") or it.get("itemSeq") or "").strip()
                        nm = (it.get("ITEM_NAME") or it.get("itemName") or "").strip()
                        material = (it.get("MATERIAL_NAME") or it.get("material_name") or "").strip()
                        pid: Optional[int] = None
                        if seq and seq in by_seq:
                            pid = by_seq[seq]
                        else:
                            nn = _norm(nm)
                            cands = by_name.get(nn)
                            if cands:
                                pid = cands[0]
                        if not pid or not material:
                            continue
                        entries = parse_material_name(material)
                        if not entries:
                            continue
                        for en, sv, su in entries:
                            upsert_ing(session, pid, en, sv, su)
                        session.commit()
                        updated += 1
                    except Exception:
                        session.rollback()
                        continue
                if args.sleep:
                    time.sleep(args.sleep)

            print(f"[done] page_scan pages={processed_pages} updated={updated}")

    # Choose mode
    if args.page_scan:
        ingest_by_pages()
    else:
        ingest_per_pill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
