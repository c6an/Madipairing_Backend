#!/usr/bin/env python3
"""
Build product-level contraindication pairs and store into pill_interactions_local,
derived from ingredient-level interactions + pill_ingredients.

Approach
 1) Load ingredients name -> id map
 2) Load pill lists per ingredient id
 3) Stream drug_interactions_local rows and for each (A,B), produce pill pairs
    (all pills containing A) x (all pills containing B), restrict to oral pills (heuristic)
 4) Upsert into pill_interactions_local with highest severity

Env
  - DATABASE_URL

Usage
  python scripts/build_pill_conflicts.py --limit 5000 --only-missing --oral-only

Notes
  - To avoid explosion, you can set --max-pairs-per-ing-pair
  - Severity rank: contraindicated > high > moderate > low
"""

from __future__ import annotations

import argparse
from typing import Dict, List, Tuple, Optional, Iterable

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from dotenv import load_dotenv

load_dotenv()


SEV_RANK = {"contraindicated": 4, "high": 3, "moderate": 2, "low": 1}


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build pill-level contraindication pairs")
    p.add_argument("--limit", type=int, default=None, help="Max interaction rows to process")
    p.add_argument("--offset", type=int, default=0, help="Offset in interaction rows")
    p.add_argument("--only-missing", action="store_true", help="Only create pairs not present yet")
    p.add_argument("--oral-only", action="store_true", help="Keep only oral solid dosage forms (heuristic on pills.form/name)")
    p.add_argument("--max-pairs-per-ing-pair", type=int, default=2000, help="Cap pairs per ingredient pair to avoid explosion")
    return p.parse_args(argv)


def is_oral_form(name: str | None, form: str | None) -> bool:
    t = f"{form or ''} {name or ''}".lower()
    exclude = [
        "주사", "주입", "용액", "시럽", "현탁", "점안", "점비", "연고", "크림", "겔", "패치", "흡입", "좌약",
        "injection", "solution", "syrup", "suspension", "ophthalmic", "cream", "ointment", "gel", "patch", "enema",
    ]
    if any(k in t for k in exclude):
        return False
    include = [
        "정", "필름코팅정", "당의정", "서방정", "캡슐", "경질캡슐", "연질캡슐", "과립", "분말", "정제",
        "tablet", "tab", "capsule", "granule", "powder",
    ]
    return any(k in t for k in include)


def main() -> int:
    import os

    args = parse_args()
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set")
    engine = create_engine(url, pool_pre_ping=True)

    with Session(engine) as db:
        # Map ingredient name -> id
        ing_rows = db.execute(text("SELECT id, name FROM ingredients")).all()
        name_to_ing: Dict[str, int] = {str(n).strip(): int(i) for i, n in ing_rows}
        if not name_to_ing:
            print("[warn] ingredients table is empty; nothing to build")
            return 0

        # Build pill lists per ingredient id
        pi_rows = db.execute(text("SELECT pill_id, ingredient_id FROM pill_ingredients")).all()
        ing_to_pills: Dict[int, List[int]] = {}
        for pid, iid in pi_rows:
            ing_to_pills.setdefault(int(iid), []).append(int(pid))

        # Load pill meta for oral-only filter
        oral_keep: Optional[set[int]] = None
        if args.oral_only:
            meta = db.execute(text("SELECT id, name, form FROM pills")).all()
            keep = set()
            for pid, nm, fm in meta:
                if is_oral_form(nm, fm):
                    keep.add(int(pid))
            oral_keep = keep

        # Stream interactions
        rows = db.execute(
            text(
                """
                SELECT ingredient_a_name, ingredient_b_name, severity, description, source
                FROM drug_interactions_local
                ORDER BY id
                OFFSET :off
                """ + (" LIMIT :lim" if args.limit is not None else "")
            ),
            {"off": args.offset, "lim": args.limit or 10**9},
        ).all()

        created = 0
        scanned = 0
        for a_name, b_name, sev, desc, src in rows:
            scanned += 1
            ia = name_to_ing.get(str(a_name).strip())
            ib = name_to_ing.get(str(b_name).strip())
            if not ia or not ib:
                continue
            pills_a = ing_to_pills.get(ia, [])
            pills_b = ing_to_pills.get(ib, [])
            if not pills_a or not pills_b:
                continue
            # Cap pairs per ing pair
            cap = args.max_pairs_per_ing_pair
            cnt = 0
            for pa in pills_a:
                if oral_keep is not None and pa not in oral_keep:
                    continue
                for pb in pills_b:
                    if pa == pb:
                        continue
                    if oral_keep is not None and pb not in oral_keep:
                        continue
                    lo = pa if pa < pb else pb
                    hi = pb if pa < pb else pa
                    # Upsert: prefer higher severity
                    existing = db.execute(
                        text(
                            "SELECT id, severity FROM pill_interactions_local WHERE pill_lo_id=:lo AND pill_hi_id=:hi"
                        ),
                        {"lo": lo, "hi": hi},
                    ).first()
                    if not existing:
                        db.execute(
                            text(
                                """
                                INSERT INTO pill_interactions_local (pill_lo_id, pill_hi_id, severity, description, source)
                                VALUES (:lo, :hi, :sev, :desc, :src)
                                """
                            ),
                            {"lo": lo, "hi": hi, "sev": sev, "desc": desc, "src": src},
                        )
                        created += 1
                    else:
                        ex_id, ex_sev = existing
                        if SEV_RANK.get((sev or '').lower(), 0) > SEV_RANK.get((ex_sev or '').lower(), 0):
                            db.execute(
                                text("UPDATE pill_interactions_local SET severity=:sev, description=:desc, source=:src WHERE id=:id"),
                                {"sev": sev, "desc": desc, "src": src, "id": ex_id},
                            )
                    cnt += 1
                    if cnt >= cap:
                        break
                if cnt >= cap:
                    break
            if scanned % 200 == 0:
                db.commit()
        db.commit()
        print(f"[done] scanned={scanned} created/updated~={created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

