#!/usr/bin/env python3
"""
Ingest contraindicated ingredient pairs from MFDS DUR API into drug_interactions_local.

Source API: DURIrdntInfoService03/getUsjntTabooInfoList02 (병용금기 항목 목록)

Env:
  - DATABASE_URL
  - DUR_SERVICE_KEY (or DUR_INGR_BASE/DUR_BASE with key)

Usage:
  python scripts/ingest_dur_interactions.py --max-pages 50 --page-size 100 --sleep 0.4

Notes:
  - Items are treated as severity "contraindicated" by default.
  - Name fields vary; we try common variants like INGR_KOR_NAME / MIXTURE_INGR_KOR_NAME.
"""

from __future__ import annotations

import argparse
import os
import time
from typing import Iterable, Optional, List

import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from dotenv import load_dotenv


load_dotenv()

DUR_BASE = os.getenv("DUR_INGR_BASE", "https://apis.data.go.kr/1471000/DURIrdntInfoService03")
TABOO_ENDPOINT = f"{DUR_BASE}/getUsjntTabooInfoList02"


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ingest DUR contraindicated ingredient pairs")
    p.add_argument("--start-page", type=int, default=1)
    p.add_argument("--max-pages", type=int, default=50)
    p.add_argument("--page-size", type=int, default=100)
    p.add_argument("--sleep", type=float, default=0.35)
    return p.parse_args(argv)


def get_db_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set")
    return url


def get_key() -> str:
    key = os.getenv("DUR_SERVICE_KEY") or os.getenv("DUR_ITEM_SERVICE_KEY")
    if not key:
        raise SystemExit("DUR_SERVICE_KEY (or DUR_ITEM_SERVICE_KEY) not set")
    return key


def http_get_json(url: str, params: dict, timeout: float = 12.0) -> dict | None:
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


def extract_items(payload: dict | None) -> List[dict]:
    if not payload or not isinstance(payload, dict):
        return []
    body = None
    if "response" in payload and isinstance(payload["response"], dict):
        body = payload["response"].get("body")
    else:
        body = payload.get("body")
    if not isinstance(body, dict):
        return []
    items = body.get("items")
    if not items:
        return []
    # Case 1: items is a dict with key 'item'
    if isinstance(items, dict):
        item = items.get("item")
        if item is None:
            return []
        if isinstance(item, list):
            return item
        return [item]
    # Case 2: items is a list, each element may be dict with 'item' key or the item itself
    if isinstance(items, list):
        out: List[dict] = []
        for e in items:
            if isinstance(e, dict) and "item" in e and isinstance(e["item"], dict):
                out.append(e["item"])  # unwrap
            elif isinstance(e, dict):
                out.append(e)
        return out
    return []


def pick_any(it: dict, *keys: str) -> Optional[str]:
    for k in keys:
        v = it.get(k) if isinstance(it, dict) else None
        if v is None and isinstance(it, dict):
            # also try case-insensitive
            for kk, vv in it.items():
                if isinstance(kk, str) and kk.lower() == k.lower():
                    v = vv
                    break
        if v:
            s = str(v).strip()
            if s:
                return s
    return None


def upsert_pair(db: Session, a: str, b: str, severity: str, description: Optional[str], source: str) -> None:
    # Keep a canonical order on names to reduce duplicates (lexicographic)
    aa, bb = (a, b) if a <= b else (b, a)
    ex = db.execute(
        text(
            "SELECT id FROM drug_interactions_local WHERE ingredient_a_name=:a AND ingredient_b_name=:b AND source=:s"
        ),
        {"a": aa, "b": bb, "s": source},
    ).first()
    if not ex:
        db.execute(
            text(
                """
                INSERT INTO drug_interactions_local (ingredient_a_name, ingredient_b_name, severity, description, source)
                VALUES (:a, :b, :sev, :desc, :src)
                """
            ),
            {"a": aa, "b": bb, "sev": severity, "desc": description, "src": source},
        )
    else:
        # Update text if empty, keep severity as contraindicated
        db.execute(
            text("UPDATE drug_interactions_local SET description=COALESCE(drug_interactions_local.description,:d) WHERE id=:id"),
            {"d": description, "id": ex[0]},
        )


def main() -> int:
    args = parse_args()
    url = get_db_url()
    key = get_key()
    engine = create_engine(url, pool_pre_ping=True)

    created = 0
    scanned_pages = 0
    with Session(engine) as db:
        tried_decoded = False
        for page in range(args.start_page, args.start_page + args.max_pages):
            params = {"serviceKey": key, "type": "json", "pageNo": page, "numOfRows": args.page_size}
            data = http_get_json(TABOO_ENDPOINT, params)
            items = extract_items(data)
            if page == args.start_page:
                try:
                    hdr = (data.get("response", {}) or {}).get("header") if isinstance(data, dict) else None
                    if not hdr and isinstance(data, dict):
                        hdr = data.get("header")
                    print(f"[debug] header={hdr} items_type={'none' if not items else type(items).__name__}")
                except Exception:
                    pass
            # Fallback: if first page empty, try URL-decoded key once
            if page == args.start_page and not items and not tried_decoded:
                try:
                    import urllib.parse
                    key_dec = urllib.parse.unquote(key)
                    if key_dec and key_dec != key:
                        tried_decoded = True
                        key = key_dec
                        params["serviceKey"] = key_dec
                        data = http_get_json(TABOO_ENDPOINT, params)
                        items = extract_items(data)
                except Exception:
                    pass
            if not items:
                print("[warn] no items; stopping at page", page)
                break
            scanned_pages += 1
            for it in items:
                a = pick_any(it, "INGR_KOR_NAME", "INGR_NAME", "INGR_ENG_NAME")
                b = pick_any(it, "MIXTURE_INGR_KOR_NAME", "MIXTURE_INGR_NAME", "MIXTURE_INGR_ENG_NAME")
                if not a or not b:
                    continue
                desc = pick_any(it, "PROHBT_CONTENT", "PROHBT_CONT", "PROHBT_REASON", "PROHIBITION_CONTENT")
                upsert_pair(db, a, b, severity="contraindicated", description=desc, source="dur_taboo")
                created += 1
            db.commit()
            if args.sleep:
                time.sleep(args.sleep)
    print(f"[done] pages={scanned_pages} pairs~={created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
