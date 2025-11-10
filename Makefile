# Makefile for DB migration, data seeding and caches

# Variables (override via: make target VAR=value)
PY ?= python
CSV ?= OpenData_PotOpenTabletIdntfcC20251030.csv
LIMIT ?=

# DUR ingestion tuning
DUR_SLEEP ?= 0.35
DUR_MAX_PAGES ?= 50
PAGE_SIZE ?= 100
ONLY_MISSING ?= 1
PAGE_SCAN ?= 0

# Build pill-level conflicts
ORAL_ONLY ?= 1
MAX_PAIRS_PER ?= 2000

# Optional MFDS JSONL cache path
MFDS_JSONL ?=

.PHONY: help migrate ingest-pills enrich-drb ingest-ingredients ingest-interactions build-conflicts mfds-ingest init-db all

help:
	@echo "Targets:"
	@echo "  migrate               Ensure DB exists and run alembic upgrade head"
	@echo "  ingest-pills          Ingest pills from CSV -> pills (no enrich)"
	@echo "  enrich-drb            Enrich pills with DrbEasy summaries -> pill_extra_info/pill_summaries"
	@echo "  ingest-ingredients    Fetch DUR MATERIAL_NAME -> ingredients/pill_ingredients"
	@echo "  ingest-interactions   Fetch DUR 금기 성분쌍 -> drug_interactions_local"
	@echo "  build-conflicts       Build 제품-제품 금기 -> pill_interactions_local"
	@echo "  mfds-ingest           Ingest MFDS cache JSONL -> pill_extra_info/pill_summaries"
	@echo "  init-db               migrate + ingest-pills + ingest-ingredients + ingest-interactions + build-conflicts"
	@echo "Variables (override: make <target> VAR=val):"
	@echo "  CSV=$(CSV) LIMIT=$(LIMIT) DUR_SLEEP=$(DUR_SLEEP) DUR_MAX_PAGES=$(DUR_MAX_PAGES) PAGE_SIZE=$(PAGE_SIZE)"
	@echo "  ONLY_MISSING=$(ONLY_MISSING) PAGE_SCAN=$(PAGE_SCAN) ORAL_ONLY=$(ORAL_ONLY) MAX_PAIRS_PER=$(MAX_PAIRS_PER)"
	@echo "  MFDS_JSONL=$(MFDS_JSONL)"

migrate:
	$(PY) scripts/ensure_db_and_migrate.py

ingest-pills:
	$(PY) scripts/bootstrap_data.py --csv $(CSV) --no-enrich $(if $(LIMIT),--limit $(LIMIT),)

enrich-drb:
	$(PY) scripts/bootstrap_data.py --csv $(CSV) --no-ingest $(if $(LIMIT),--limit $(LIMIT),)

ingest-ingredients:
	@if [ "$(PAGE_SCAN)" = "1" ]; then \
	  $(PY) scripts/ingest_dur_ingredients.py --page-scan --start-page 1 --max-pages $(DUR_MAX_PAGES) --page-size $(PAGE_SIZE) $(if $(ONLY_MISSING),--only-missing,) --sleep $(DUR_SLEEP); \
	else \
	  $(PY) scripts/ingest_dur_ingredients.py $(if $(ONLY_MISSING),--only-missing,) $(if $(LIMIT),--limit $(LIMIT),) --sleep $(DUR_SLEEP); \
	fi

ingest-interactions:
	$(PY) scripts/ingest_dur_interactions.py --max-pages $(DUR_MAX_PAGES) --page-size $(PAGE_SIZE) --sleep $(DUR_SLEEP)

build-conflicts:
	$(PY) scripts/build_pill_conflicts.py $(if $(ORAL_ONLY),--oral-only,) --only-missing --max-pairs-per-ing-pair $(MAX_PAIRS_PER)

mfds-ingest:
	@if [ -z "$(MFDS_JSONL)" ]; then \
	  echo "MFDS_JSONL is empty. Provide: make mfds-ingest MFDS_JSONL=mfds_cache.jsonl"; \
	  exit 2; \
	fi
	$(PY) scripts/ingest_mfds_cache.py --in $(MFDS_JSONL) --store-summary

init-db: migrate ingest-pills ingest-ingredients ingest-interactions build-conflicts

all: init-db enrich-drb
	@echo "All done"

