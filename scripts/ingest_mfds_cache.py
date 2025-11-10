#!/usr/bin/env python3
"""
Ingest MFDS cache JSONL (from crawl_mfds_cache.py) into DB tables.

Behavior:
 - For each line: upsert into pill_extra_info (effect_summary_short/dosage_summary_short/warnings_summary_short)
 - Optionally, also store a compact 4-5 line summary into pill_summaries with model_name='mfds_cache'

Usage:
  python scripts/ingest_mfds_cache.py --in mfds_cache.jsonl --store-summary

Env:
  - DATABASE_URL
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Optional

from sqlalchemy import create_engine, text
import logging
from sqlalchemy.orm import Session
from dotenv import load_dotenv


load_dotenv()
logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
logger = logging.getLogger("mfds_ingest")


def get_db_url() -> str:
    url = os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL not set")
    return url


def _clean_mfds_text(s: Optional[str]) -> Optional[str]:
    if not s:
        return None
    import re
    t = str(s)
    # Remove UI artifacts commonly seen on MFDS pages
    t = re.sub(r"폴딩 버튼", " ", t)
    t = re.sub(r"(PDF|XML|HTML)다운로드", " ", t)
    t = re.sub(r"변경이력", " ", t)
    # Remove repeated section headings when duplicated inline
    t = re.sub(r"(효능효과|효능·효과|용법용량|용법·용량|사용상의\s*주의사항)\s*", " ", t)
    # Collapse whitespace
    t = re.sub(r"\s+", " ", t).strip()
    return t or None


def _shorten(s: Optional[str], max_len: int = 320) -> Optional[str]:
    if not s:
        return None
    t = str(s).strip()
    return t[:max_len] + ("…" if len(t) > max_len else "")


def summarize_lines(efficacy: Optional[str], dosage: Optional[str], warnings: Optional[str]) -> str:
    lines = []
    ef = _shorten(_clean_mfds_text(efficacy))
    ds = _shorten(_clean_mfds_text(dosage))
    wr = _shorten(_clean_mfds_text(warnings))
    if ef:
        lines.append(f"효능: {ef}")
    if ds:
        lines.append(f"사용법: {ds}")
    if wr:
        lines.append(f"주의: {wr}")
    return "\n".join(lines[:5])


def main() -> int:
    p = argparse.ArgumentParser(description="Ingest MFDS cache JSONL into DB")
    p.add_argument("--in", dest="in_path", required=True, help="Input JSONL path (from crawl_mfds_cache.py)")
    p.add_argument("--store-summary", action="store_true", help="Also store compact 3-line summary into pill_summaries(model_name='mfds_cache')")
    args = p.parse_args()

    eng = create_engine(get_db_url(), pool_pre_ping=True)
    ins_pei = text(
        """
        INSERT INTO pill_extra_info (pill_id, description, effect_url, dosage_url, notice_url, updated_at,
                                     effect_summary_short, dosage_summary_short, warnings_summary_short)
        VALUES (:pid, NULL, NULL, NULL, NULL, now(), :ef, :ds, :wr)
        ON CONFLICT (pill_id) DO UPDATE SET
          effect_summary_short = COALESCE(EXCLUDED.effect_summary_short, pill_extra_info.effect_summary_short),
          dosage_summary_short = COALESCE(EXCLUDED.dosage_summary_short, pill_extra_info.dosage_summary_short),
          warnings_summary_short = COALESCE(EXCLUDED.warnings_summary_short, pill_extra_info.warnings_summary_short),
          updated_at = now()
        """
    )
    ins_sum = text(
        """
        INSERT INTO pill_summaries (pill_id, model_name, source, summary, created_at)
        VALUES (:pid, 'mfds_cache', 'MFDS getItemDetailCache', :sum, now())
        ON CONFLICT (pill_id, model_name) DO UPDATE SET summary=EXCLUDED.summary, created_at=now()
        """
    )

    ok = 0
    upd_sum = 0
    with Session(eng) as db:
        with open(args.in_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                pid = obj.get("pill_id")
                if not pid:
                    continue
                ef = _clean_mfds_text((obj.get("efficacy") or "").strip() or None)
                ds = _clean_mfds_text((obj.get("dosage") or "").strip() or None)
                wr = _clean_mfds_text((obj.get("warnings") or "").strip() or None)
                # Upsert into pill_extra_info
                db.execute(ins_pei, {"pid": int(pid), "ef": ef, "ds": ds, "wr": wr})
                if args.store_summary:
                    summary_txt = summarize_lines(ef, ds, wr)
                    if summary_txt:
                        db.execute(ins_sum, {"pid": int(pid), "sum": summary_txt})
                        upd_sum += 1
                ok += 1
            db.commit()
    logger.info(f"ingest done: rows={ok} summaries={upd_sum}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
