#!/usr/bin/env python3
"""
Bootstrap Medipairing DB with pill data and summaries on a new server.

Steps (configurable):
 1) Ingest pills from MFDS CSV (낱알 식별) into `pills` table (upsert)
 2) Enrich each pill with DrbEasyDrugInfoService (15075057) and store short summaries
    into `pill_extra_info` (effect/dosage/warnings short) and/or `pill_summaries`.

Environment (.env / process):
  - DATABASE_URL=postgresql+psycopg://USER:PASS@HOST:PORT/DB
  - DATA_GO_SERVICE_KEY_DEC=...  (권장: 디코딩 키)
    또는 DATA_GO_SERVICE_KEY_ENC / DATA_GO_SERVICE_KEY

Usage examples:
  python scripts/bootstrap_data.py --csv OpenData_PotOpenTabletIdntfcC20251030.csv --limit 500
  python scripts/bootstrap_data.py --no-ingest --start 0 --limit 1000

Notes:
 - Assumes Alembic migrations have been applied (tables exist). The script will
   fail fast if `pills` is missing.
 - Applies gentle rate limiting to respect data.go.kr.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
import random
from typing import Optional, Iterable, Dict, Tuple
from urllib.parse import unquote

from dotenv import load_dotenv
import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from dotenv import load_dotenv

load_dotenv()

DRB_URL = "https://apis.data.go.kr/1471000/DrbEasyDrugInfoService/getDrbEasyDrugList"
DUR_URL = "https://apis.data.go.kr/1471000/DURPrdlstInfoService03/getDurPrdlstInfoList03"

# Load .env once at import time
load_dotenv()


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set. Put it in .env")
    return url


def get_service_key() -> str:
    key = (
        os.getenv("DATA_GO_SERVICE_KEY_DEC")
        or os.getenv("DATA_GO_SERVICE_KEY_ENC")
        or os.getenv("DATA_GO_SERVICE_KEY")
    )
    if not key:
        raise SystemExit("DATA_GO_SERVICE_KEY_{DEC|ENC} not set. Put it in .env")
    # Prefer decoded; if encoded provided, requests will encode again safely.
    return key


def get_dur_key() -> Optional[str]:
    return (
        os.getenv("DUR_ITEM_SERVICE_KEY")
        or os.getenv("DUR_SERVICE_KEY")
        or None
    )


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bootstrap pills and summaries")
    p.add_argument("--csv", default="OpenData_PotOpenTabletIdntfcC20251030.csv", help="MFDS pill CSV path")
    p.add_argument("--start", type=int, default=0, help="Start offset for enrich step")
    p.add_argument("--limit", type=int, default=None, help="Max rows for ingest/enrich")
    p.add_argument("--no-ingest", action="store_true", help="Skip CSV ingest step")
    p.add_argument("--no-enrich", action="store_true", help="Skip DrbEasy enrich step")
    p.add_argument("--sleep", type=float, default=0.35, help="Sleep seconds between API calls")
    p.add_argument("--ingredients-csv", default=None, help="Optional CSV mapping for ingredients (external_code/ingredient/strength/unit)")
    return p.parse_args(argv)


def ensure_tables(session: Session) -> None:
    # Fail fast if pills is missing
    ok = session.execute(text("SELECT to_regclass('public.pills') IS NOT NULL")).scalar()
    if not ok:
        raise SystemExit("Table 'pills' not found. Run Alembic migrations first.")


def ingest_ingredients_from_csv(session: Session, path: str, limit: Optional[int] = None) -> tuple[int, int, int]:
    """
    Load ingredients from a user-provided CSV with columns:
      external_code, ingredient, strength_value, strength_unit
    Optionally pill_name can be used instead of external_code, with a best-effort match.
    """
    total = 0
    added = 0
    skipped = 0
    import csv as _csv
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = _csv.DictReader(f)
        for row in reader:
            if limit is not None and total >= limit:
                break
            total += 1
            ext = (row.get("external_code") or "").strip()
            pname = (row.get("pill_name") or "").strip()
            ingr = (row.get("ingredient") or "").strip()
            sval = (row.get("strength_value") or "").strip()
            sunit = (row.get("strength_unit") or "").strip()
            if not ingr:
                skipped += 1
                continue
            # resolve pill_id
            pid = None
            if ext:
                pid = session.execute(text("SELECT id FROM pills WHERE external_code=:e"), {"e": ext}).scalar()
            if not pid and pname:
                pid_row = session.execute(text("SELECT id FROM pills WHERE name ILIKE :n ORDER BY length(name) DESC LIMIT 1"), {"n": f"%{pname}%"}).first()
                pid = pid_row[0] if pid_row else None
            if not pid:
                skipped += 1
                continue
            # upsert ingredient
            ing_id = session.execute(text("SELECT id FROM ingredients WHERE name=:n"), {"n": ingr}).scalar()
            if not ing_id:
                ing_id = session.execute(text("INSERT INTO ingredients(name) VALUES(:n) RETURNING id"), {"n": ingr}).scalar()
            # upsert pill_ingredient
            session.execute(text(
                """
                INSERT INTO pill_ingredients (pill_id, ingredient_id, strength_value, strength_unit)
                VALUES (:pid, :iid, :sv, :su)
                ON CONFLICT (pill_id, ingredient_id) DO UPDATE SET
                  strength_value = COALESCE(EXCLUDED.strength_value, pill_ingredients.strength_value),
                  strength_unit = COALESCE(EXCLUDED.strength_unit, pill_ingredients.strength_unit)
                """
            ), {"pid": pid, "iid": ing_id, "sv": (float(sval) if sval else None), "su": (sunit or None)})
            added += 1
        session.commit()
    return total, added, skipped


def build_pill_record(row: dict[str, str]) -> dict[str, Optional[str]]:
    def _clean(v: Optional[str]) -> str:
        s = str(v or "").strip()
        # Treat placeholder values as empty
        if s in {"-", "없음", "N/A", "n/a", "NULL", "null", "."}:
            return ""
        return s
    def coalesce(*vals: Optional[str]) -> str:
        for v in vals:
            s = _clean(v)
            if s:
                return s
        return ""

    name = coalesce(row.get("품목명"))
    brand = coalesce(row.get("업소명"))
    category = coalesce(row.get("분류명"))
    form = coalesce(row.get("의약품제형"), row.get("제형코드명"))
    shape = coalesce(row.get("성상"))
    color_front = coalesce(row.get("색상앞"))
    color_back = coalesce(row.get("색상뒤"))
    color = " / ".join([c for c in (color_front, color_back) if c]) or None
    imprint1 = _clean(row.get("표기내용앞"))
    imprint2 = _clean(row.get("표기내용뒤"))
    imprint_a = _clean(row.get("표시앞"))
    imprint_b = _clean(row.get("표시뒤"))
    # Prefer explicit imprint contents; if they are placeholders, fallback to 표시앞/뒤
    imprint = " | ".join([x for x in (imprint1, imprint2) if x]) or None
    if not imprint:
        imprint = " | ".join([x for x in (imprint_a, imprint_b) if x]) or None
    image_url = coalesce(row.get("큰제품이미지"), row.get("큰 제품 이미지")) or None
    ext = coalesce(row.get("품목일련번호"), row.get("표준코드"))

    return {
        "external_code": ext or None,
        "name": name or None,
        "brand": brand or None,
        "category": category or None,
        "form": form or None,
        "shape": shape or None,
        "color": color,
        "imprint": imprint,
        "image_url": image_url,
    }


def ingest_csv(session: Session, csv_path: str, limit: Optional[int] = None) -> tuple[int, int, int]:
    total = 0
    written = 0
    skipped = 0
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise SystemExit("CSV header missing")
        for row in reader:
            if limit is not None and total >= limit:
                break
            total += 1
            rec = build_pill_record(row)
            if not rec["name"]:
                skipped += 1
                continue
            stmt = text(
                """
                INSERT INTO pills (external_code, name, brand, category, form, shape, color, imprint, image_url, is_active, created_at, updated_at)
                VALUES (:external_code, :name, :brand, :category, :form, :shape, :color, :imprint, :image_url, TRUE, now(), now())
                ON CONFLICT (id) DO NOTHING
                """
            )
            # Upsert by external_code if possible
            if rec["external_code"]:
                stmt = text(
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
                )
            session.execute(stmt, rec)
            written += 1
        session.commit()
    return total, written, skipped


def drb_fetch_one(item_name: str, service_key: str, timeout: float = 10.0) -> Optional[dict]:
    params = {
        "serviceKey": service_key,
        "type": "json",
        "pageNo": 1,
        "numOfRows": 5,
        "itemName": item_name,
    }
    r = requests.get(DRB_URL, params=params, timeout=timeout)
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except Exception:
        return None
    body = data.get("body", {}) if isinstance(data, dict) else {}
    items = body.get("items") if isinstance(body, dict) else None
    if not items:
        items = data.get("items") if isinstance(data, dict) else None
    if isinstance(items, dict):
        items = [items]
    if not items:
        return None
    # choose first; could improve by exact match
    return items[0]


def load_drb_cache(path: str) -> Tuple[Dict[str, dict], Dict[str, dict]]:
    """Load JSONL cache into two indexes: by itemSeq and by normalized itemName."""
    by_seq: Dict[str, dict] = {}
    by_name: Dict[str, dict] = {}
    try:
        import json
    except Exception:
        raise SystemExit("json module not available")
    def norm(s: str) -> str:
        return "".join(ch for ch in (s or "") if ch.isalnum()).lower()
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            seq = str(obj.get("itemSeq") or "").strip()
            name = str(obj.get("itemName") or "").strip()
            if seq:
                by_seq.setdefault(seq, obj)
            if name:
                by_name.setdefault(norm(name), obj)
    return by_seq, by_name


def summarize_first_sentence(s: Optional[str], max_len: int = 200) -> Optional[str]:
    if not s:
        return None
    # naive sentence cut
    s = s.replace("\r", " ").replace("\n", " ")
    s = " ".join(s.split())
    for sep in ["다. ", "요. ", ". ", ".", "다."]:
        idx = s.find(sep)
        if idx != -1 and idx + len(sep) > 3:
            out = s[: idx + len(sep)]
            return out if len(out) <= max_len else out[: max_len - 1] + "…"
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def enrich_with_drb(
    session: Session,
    start: int = 0,
    limit: Optional[int] = None,
    sleep_s: float = 0.35,
    progress_interval: int = 200,
    cache_by_seq: Optional[Dict[str, dict]] = None,
    cache_by_name: Optional[Dict[str, dict]] = None,
) -> tuple[int, int]:
    key = None if (cache_by_seq or cache_by_name) else get_service_key()
    dur_key = get_dur_key()
    rows = session.execute(
        text(
            "SELECT id, name FROM pills ORDER BY id OFFSET :off LIMIT :lim"
            if limit is not None
            else "SELECT id, name FROM pills ORDER BY id OFFSET :off"
        ),
        {"off": start, "lim": limit or 10**9},
    ).all()
    processed = 0
    hits = 0
    total = len(rows)
    for pid, name in rows:
        processed += 1
        try:
            item = None
            if cache_by_seq or cache_by_name:
                # Prefer external_code as itemSeq if numeric
                seq = session.execute(text("SELECT external_code FROM pills WHERE id=:pid"), {"pid": pid}).scalar()
                seq_s = str(seq or "").strip()
                if seq_s.isdigit() and cache_by_seq:
                    item = cache_by_seq.get(seq_s)
                if not item and cache_by_name:
                    def norm(s: str) -> str:
                        return "".join(ch for ch in (s or "") if ch.isalnum()).lower()
                    item = cache_by_name.get(norm(name))
            else:
                item = drb_fetch_one(name, key)
            if not item:
                continue
            efcy = item.get("efcyQesitm")
            use = item.get("useMethodQesitm")
            warn = (item.get("atpnWarnQesitm") or "") + ("\n" + item.get("atpnQesitm") if item.get("atpnQesitm") else "")
            efcy_s = summarize_first_sentence(efcy)
            use_s = summarize_first_sentence(use)
            warn_s = summarize_first_sentence(warn)

            # upsert pill_extra_info
            session.execute(
                text(
                    """
                    INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at, effect_summary_short, dosage_summary_short, warnings_summary_short)
                    VALUES (:pid, NULL, NULL, NULL, NULL, now(), :ef, :us, :wr)
                    ON CONFLICT (pill_id) DO UPDATE SET
                      effect_summary_short = EXCLUDED.effect_summary_short,
                      dosage_summary_short = EXCLUDED.dosage_summary_short,
                      warnings_summary_short = EXCLUDED.warnings_summary_short,
                      updated_at = now()
                    """
                ),
                {"pid": pid, "ef": efcy_s, "us": use_s, "wr": warn_s},
            )

            # upsert pill_summaries (combined 4~5 lines)
            lines = []
            if efcy_s:
                lines.append(f"효능: {efcy_s}")
            if use_s:
                lines.append(f"사용법: {use_s}")
            if warn_s:
                lines.append(f"주의: {warn_s}")
            summary = "\n".join(lines[:5]) if lines else None
            if summary:
                session.execute(
                    text(
                        """
                        INSERT INTO pill_summaries (pill_id, model_name, source, summary, created_at)
                        VALUES (:pid, :model, :src, :sum, now())
                        ON CONFLICT (pill_id, model_name) DO UPDATE SET summary = EXCLUDED.summary, created_at = now()
                        """
                    ),
                    {"pid": pid, "model": "drb_easy", "src": "DrbEasyDrugInfoService", "sum": summary},
                )
            # If no warnings short and DUR key available, set link summary from DUR doc id
            if not warn_s and dur_key:
                try:
                    dur_params = {
                        "serviceKey": dur_key,
                        "type": "json",
                        "pageNo": 1,
                        "numOfRows": 1,
                        "itemName": name,
                    }
                    r = requests.get(DUR_URL, params=dur_params, timeout=8)
                    if r.status_code == 200:
                        d = r.json()
                        body = d.get("body", {}) if isinstance(d, dict) else {}
                        it = None
                        items = body.get("items") if isinstance(body, dict) else None
                        if isinstance(items, dict):
                            it = items
                        elif isinstance(items, list) and items:
                            it = items[0]
                        if it:
                            nb = it.get("NB_DOC_ID") or it.get("nb_doc_id")
                            if nb:
                                warn_link = f"첨부 문서 참조 {nb}"
                                session.execute(
                                    text(
                                        """
                                        INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at, effect_summary_short, dosage_summary_short, warnings_summary_short)
                                        VALUES (:pid, NULL, NULL, NULL, :nb, now(), :ef, :us, :wr)
                                        ON CONFLICT (pill_id) DO UPDATE SET
                                          warnings_summary_short = COALESCE(pill_extra_info.warnings_summary_short, EXCLUDED.warnings_summary_short),
                                          notice_url = COALESCE(EXCLUDED.notice_url, pill_extra_info.notice_url),
                                          updated_at = now()
                                        """
                                    ),
                                    {"pid": pid, "nb": nb, "ef": efcy_s, "us": use_s, "wr": warn_link},
                                )
                                # also update summaries if empty warnings
                                if summary and "주의:" not in summary and "경고:" not in summary:
                                    summary2 = summary + ("\n주의: " + warn_link)
                                    session.execute(
                                        text(
                                            """
                                            INSERT INTO pill_summaries (pill_id, model_name, source, summary, created_at)
                                            VALUES (:pid, :model, :src, :sum, now())
                                            ON CONFLICT (pill_id, model_name) DO UPDATE SET summary = EXCLUDED.summary, created_at = now()
                                            """
                                        ),
                                        {"pid": pid, "model": "drb_easy", "src": "DrbEasyDrugInfoService+dur", "sum": summary2},
                                    )
                except Exception:
                    pass
            session.commit()
            hits += 1
        except requests.RequestException:
            session.rollback()
        except Exception:
            session.rollback()
        if progress_interval and processed % progress_interval == 0:
            print(f"[enrich] {processed}/{total} hits={hits}")
            sys.stdout.flush()
        if not (cache_by_seq or cache_by_name):
            time.sleep(sleep_s + random.uniform(0.0, 0.15))
    return processed, hits


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    engine = create_engine(get_database_url(), pool_pre_ping=True)
    with Session(engine) as session:
        ensure_tables(session)
        if not args.no_ingest:
            if not os.path.exists(args.csv):
                print(f"[SKIP] CSV not found: {args.csv}")
            else:
                t, w, s = ingest_csv(session, args.csv, args.limit)
                print(f"[ingest] total={t} written={w} skipped={s}")
        # optional ingredients mapping
        ic = args.ingredients_csv or os.getenv("INGREDIENTS_CSV")
        if ic and os.path.exists(ic):
            t2, a2, s2 = ingest_ingredients_from_csv(session, ic, None)
            print(f"[ingredients] rows={t2} added={a2} skipped={s2}")
        if not args.no_enrich:
            cache_by_seq = cache_by_name = None
            cache_path = os.getenv("DRB_CACHE_FILE") or os.getenv("DRB_CACHE_JSONL")
            if cache_path and os.path.exists(cache_path):
                print(f"[cache] loading DrbEasy cache: {cache_path}")
                cache_by_seq, cache_by_name = load_drb_cache(cache_path)
                print(f"[cache] loaded: by_seq={len(cache_by_seq)} by_name={len(cache_by_name)}")
            p, h = enrich_with_drb(
                session,
                start=args.start,
                limit=args.limit,
                sleep_s=args.sleep,
                progress_interval=50,
                cache_by_seq=cache_by_seq,
                cache_by_name=cache_by_name,
            )
            print(f"[enrich] processed={p} hits={h}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
