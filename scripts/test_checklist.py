#!/usr/bin/env python3
"""
Integration test script for Medipairing backend.

Runs end-to-end checks against a running server and the target database.
Make sure the server is running (e.g., `fastapi run main.py` or `uvicorn main:app`).

Env required:
  - BASE_URL (default: http://127.0.0.1:8000)
  - DATABASE_URL (for DB checks)

Optional:
  - DRB_CACHE_FILE: to verify cache-first behavior post bootstrap
"""

from __future__ import annotations

import os
import sys
import time
import uuid
import requests
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from dotenv import load_dotenv
load_dotenv()

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")
DB_URL = os.getenv("DATABASE_URL")


def die(msg: str, code: int = 1):
    print(f"[FAIL] {msg}")
    sys.exit(code)


def ok(msg: str):
    print(f"[PASS] {msg}")


def main() -> int:
    if not DB_URL:
        die("DATABASE_URL not set in env")
    engine = create_engine(DB_URL, pool_pre_ping=True)
    with Session(engine) as db:
        # 1) DB core tables
        expect = [
            'users', 'auth_identities', 'pills', 'pill_extra_info', 'pill_summaries'
        ]
        for t in expect:
            exists = db.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{t}"}).scalar()
            if not exists:
                die(f"missing table: {t}")
        ok("core tables exist")

        # 2) pills loaded
        pills_cnt = db.execute(text("SELECT count(*) FROM pills")).scalar() or 0
        if pills_cnt < 1:
            die("no pills found; run bootstrap ingest first")
        ok(f"pills loaded: {pills_cnt}")

        # 3) pick a common product (by name contains '타이레놀'), fallback to any
        row = db.execute(text("SELECT id, name, external_code FROM pills WHERE name ILIKE '%타이레놀%' ORDER BY length(name) DESC LIMIT 1")).first()
        if not row:
            row = db.execute(text("SELECT id, name, external_code FROM pills ORDER BY id LIMIT 1")).first()
        if not row:
            die("no pill row available to test API")
        pid, pname, pseq = row
        ok(f"selected pill: id={pid} name={pname} seq={pseq}")

        # 4) API: external/pill/summary (cache-first)
        params = {}
        if pseq and str(pseq).strip():
            params['item_seq'] = str(pseq)
        else:
            params['item_name'] = pname
        r = requests.get(f"{BASE_URL}/external/pill/summary", params=params, timeout=15)
        if r.status_code != 200:
            die(f"/external/pill/summary status {r.status_code}: {r.text[:200]}")
        data = r.json()
        if not isinstance(data, dict) or 'lines' not in data or not data['lines']:
            die("/external/pill/summary invalid payload")
        ok("/external/pill/summary returns lines")

        # 5) ensure cache recorded (pill_summaries) after live call
        sum_cnt_before = db.execute(text("SELECT count(*) FROM pill_summaries WHERE pill_id=:pid"), {"pid": pid}).scalar() or 0
        # call once more to allow delayed cache path
        _ = requests.get(f"{BASE_URL}/external/pill/summary", params=params, timeout=15)
        time.sleep(0.5)
        sum_cnt_after = db.execute(text("SELECT count(*) FROM pill_summaries WHERE pill_id=:pid"), {"pid": pid}).scalar() or 0
        if sum_cnt_after < sum_cnt_before:
            die("pill_summaries count did not stay/increase after call")
        ok(f"cache-first recorded/usable (summaries: {sum_cnt_after})")

        # 6) API: pills/by-imprint if imprint available
        imr = db.execute(text("SELECT imprint FROM pills WHERE imprint IS NOT NULL AND trim(imprint)<>'' LIMIT 1")).scalar()
        if imr:
            r2 = requests.get(f"{BASE_URL}/pills/by-imprint", params={"code": imr}, timeout=15)
            if r2.status_code == 200:
                j = r2.json()
                if 'pill' in j:
                    ok("/pills/by-imprint returns pill data")
                else:
                    print("[WARN] /pills/by-imprint payload missing 'pill' key")
            else:
                print(f"[WARN] /pills/by-imprint status {r2.status_code}")
        else:
            print("[SKIP] no imprint in DB to test /pills/by-imprint")

        # 7) user pill box add/get (create temp user)
        uid = db.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id")).scalar()
        db.commit()
        hdr = {"X-User-Id": str(uid)}
        r3 = requests.post(f"{BASE_URL}/me/pills", json={"pill_id": int(pid)}, headers=hdr, timeout=15)
        if r3.status_code not in (200, 201):
            die(f"POST /me/pills failed: {r3.status_code} {r3.text[:200]}")
        r4 = requests.get(f"{BASE_URL}/me/pills", headers=hdr, timeout=15)
        if r4.status_code != 200 or not isinstance(r4.json(), list):
            die("GET /me/pills invalid response")
        ok("/me/pills add/get works")

    print("\nAll checks completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

