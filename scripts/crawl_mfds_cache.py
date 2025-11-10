#!/usr/bin/env python3
"""
Fetch MFDS item detail (nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetailCache?cacheSeq=<itemSeq>)
for a list of pills and extract efficacy/dosage/warnings/etc. Save results to JSONL.

Usage examples:
  # Priority codes first (imprint or itemSeq)
  python scripts/crawl_mfds_cache.py --codes S80 GUJUCF250 GJLF --out mfds_cache.jsonl

  # Crawl all pills in DB (by external_code numeric) in parallel
  python scripts/crawl_mfds_cache.py --all --workers 8 --out mfds_cache.jsonl --limit 20000

Env:
  - DATABASE_URL (required for --all or imprint code resolution)

Notes:
  - The endpoint is an HTML/JSON hybrid; we parse JSON when present, else fall back to HTML extraction.
  - Be polite: default small sleep; tune --workers responsibly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Iterable, Optional, Tuple, Dict, Any, List
from collections import OrderedDict

from bs4 import BeautifulSoup
import requests
import logging
from dotenv import load_dotenv

load_dotenv()

BASE = "https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetailCache"
UA = {"User-Agent": "Mozilla/5.0 (compatible; MedipairingCrawler/1.0)"}

def main() -> int:
    external_code = "199400581"  # Example external code

    url = f"{BASE}?cacheSeq={external_code}"
    resp = requests.get(url, headers=UA)
    if resp.status_code != 200:
        print(f"Failed to fetch data for code {external_code}: HTTP {resp.status_code}", file=sys.stderr)
        return 1
    soup = BeautifulSoup(resp.text, "html.parser")
    ee_box = soup.select_one("#_ee_doc")
    effects = [p.get_text(" ", strip=True) for p in ee_box.select("p")] if ee_box else []
    effect = '\n'.join(effects)
    ud_box = soup.select_one("#_ud_doc")
    lines = [p.get_text(" ", strip=True) for p in ud_box.select("p")] if ud_box else []
    usage_dosage = '\n'.join(lines)

    precautions_box = soup.select_one("#_nb_doc")

    # 2) Fallback: find by heading text containing '주의사항' and then the next info_box
    if precautions_box is None:
        heading = soup.find(["h3", "h4"], string=lambda s: s and "주의사항" in s)
        if heading:
            parent = heading.find_parent("div")
            if parent:
                precautions_box = parent.find_next("div", class_="info_box")

    if precautions_box is None:
        raise RuntimeError("Could not locate the '주의사항' (Precautions) section.")

    # --- Grouping: {title: [items...]} ---
    precautions_groups = OrderedDict()
    current_title = None

    for p in precautions_box.find_all("p", recursive=True):
        ttext = p.get_text(" ", strip=True)
        if not ttext:
            continue
        classes = p.get("class", [])
        if "title" in classes:
            current_title = ttext
            precautions_groups[current_title] = []
        else:
            if current_title is None:
                current_title = "Misc"
                precautions_groups.setdefault(current_title, [])
            precautions_groups[current_title].append(ttext)

    precaution = json.dumps(precautions_groups, ensure_ascii=False, indent=2)
    print("효과:", effect)
    print("Usage/Dosage:", usage_dosage)
    print("Precautions:", precaution)


if __name__ == "__main__":
    raise SystemExit(main())
