#!/usr/bin/env bash
set -euo pipefail

# Orchestrate DB migration + pill/ingredient/interaction seeding.
#
# Usage examples:
#   scripts/init_db.sh --csv OpenData_PotOpenTabletIdntfcC20251030.csv
#   scripts/init_db.sh --csv data.csv --limit 2000 --page-scan --dur-max-pages 80
#   scripts/init_db.sh --csv data.csv --skip-enrich  # skip DrbEasy enrichment
#   scripts/init_db.sh --mfds-jsonl mfds_cache.jsonl # optional MFDS JSONL ingest
#
# Required env:
#   DATABASE_URL=postgresql+psycopg://USER:PASS@HOST:PORT/DB
# Optional env:
#   DUR_SERVICE_KEY / DUR_ITEM_SERVICE_KEY, DATA_GO_SERVICE_KEY_DEC|ENC

CSV="OpenData_PotOpenTabletIdntfcC20251030.csv"
LIMIT=""
DUR_SLEEP="0.35"
DUR_MAX_PAGES="50"
PAGE_SIZE="100"
ONLY_MISSING=1
PAGE_SCAN=0
ORAL_ONLY=1
MAX_PAIRS_PER="2000"
SKIP_ENRICH=0
MFDS_JSONL=""

usage() {
  cat <<USAGE
Usage: $0 [options]
  --csv PATH               MFDS pill CSV path (default: ${CSV})
  --limit N                Limit pills processed in ingest/enrich (default: all)
  --dur-sleep SEC          Sleep between DUR calls (default: ${DUR_SLEEP})
  --dur-max-pages N        Max pages for DUR scans (default: ${DUR_MAX_PAGES})
  --page-size N            Rows per DUR page (default: ${PAGE_SIZE})
  --only-missing           Process only pills missing ingredients (default: on)
  --no-only-missing       Process all pills for ingredients
  --page-scan              Use DUR page scan for ingredients (faster)
  --oral-only              Keep only oral forms in product conflicts (default: on)
  --no-oral-only           Disable oral-only filter
  --max-pairs-per N        Cap per ingredient-pair (default: ${MAX_PAIRS_PER})
  --skip-enrich            Skip DrbEasy enrichment step
  --mfds-jsonl PATH        Optional MFDS JSONL to ingest into summaries
  -h|--help                Show this help
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --csv) CSV="$2"; shift 2 ;;
    --limit) LIMIT="$2"; shift 2 ;;
    --dur-sleep) DUR_SLEEP="$2"; shift 2 ;;
    --dur-max-pages) DUR_MAX_PAGES="$2"; shift 2 ;;
    --page-size) PAGE_SIZE="$2"; shift 2 ;;
    --only-missing) ONLY_MISSING=1; shift ;;
    --no-only-missing) ONLY_MISSING=0; shift ;;
    --page-scan) PAGE_SCAN=1; shift ;;
    --oral-only) ORAL_ONLY=1; shift ;;
    --no-oral-only) ORAL_ONLY=0; shift ;;
    --max-pairs-per) MAX_PAIRS_PER="$2"; shift 2 ;;
    --skip-enrich) SKIP_ENRICH=1; shift ;;
    --mfds-jsonl) MFDS_JSONL="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "[error] DATABASE_URL not set" >&2
  exit 2
fi

PY=${PY:-python}

echo "[1/6] Migrating DB …"
${PY} scripts/ensure_db_and_migrate.py

echo "[2/6] Ingest pills from CSV …"
if [[ -n "$LIMIT" ]]; then LIM_ARG=(--limit "$LIMIT"); else LIM_ARG=(); fi
${PY} scripts/bootstrap_data.py --csv "$CSV" --no-enrich "${LIM_ARG[@]}"

echo "[3/6] Ingest ingredients (DUR) …"
ING_ARGS=(--sleep "$DUR_SLEEP")
(( PAGE_SCAN )) && ING_ARGS+=(--page-scan --start-page 1 --max-pages "$DUR_MAX_PAGES" --page-size "$PAGE_SIZE")
(( ONLY_MISSING )) && ING_ARGS+=(--only-missing)
if [[ -n "$LIMIT" && $PAGE_SCAN -eq 0 ]]; then ING_ARGS+=(--limit "$LIMIT"); fi
${PY} scripts/ingest_dur_ingredients.py "${ING_ARGS[@]}"

echo "[4/6] Ingest contraindicated pairs (DUR) …"
${PY} scripts/ingest_dur_interactions.py --max-pages "$DUR_MAX_PAGES" --page-size "$PAGE_SIZE" --sleep "$DUR_SLEEP"

echo "[5/6] Build pill-level conflicts …"
BC_ARGS=(--only-missing --max-pairs-per-ing-pair "$MAX_PAIRS_PER")
(( ORAL_ONLY )) && BC_ARGS+=(--oral-only)
${PY} scripts/build_pill_conflicts.py "${BC_ARGS[@]}"

if (( SKIP_ENRICH )); then
  echo "[6/6] Skip DrbEasy enrichment (requested)"
else
  echo "[6/6] Enrich DrbEasy summaries …"
  ${PY} scripts/bootstrap_data.py --csv "$CSV" --no-ingest "${LIM_ARG[@]}"
fi

if [[ -n "$MFDS_JSONL" ]]; then
  echo "[extra] Ingest MFDS JSONL => summaries …"
  ${PY} scripts/ingest_mfds_cache.py --in "$MFDS_JSONL" --store-summary
fi

echo "[done] Initialization completed"

