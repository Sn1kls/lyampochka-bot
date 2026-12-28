.PHONY: check test fmt lint typecheck layers run migrate probe up down logs simulate announce-menu backup sync-volyn install-volyn-sync staging staging-volyn

check: lint typecheck layers test

lint:
	uv run ruff format --check .
	uv run ruff check .

typecheck:
	uv run mypy src

layers:
	uv run lint-imports

test:
	uv run pytest -q

fmt:
	uv run ruff format .
	uv run ruff check --fix .

run:
	uv run python -m poweron all

migrate:
	uv run alembic upgrade head

probe:
	uv run python scripts/probe.py

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f bot

simulate:
	docker compose exec bot python scripts/simulate_update.py

announce-menu:
	docker compose exec -T bot python scripts/announce_menu.py $(VERSION)

# A test bot on this Mac with its own token and database (README, «Staging»).
staging:
	@test -f .env.staging || (echo "create .env.staging first, see README «Staging»" && exit 1)
	mkdir -p data
	ENV_FILE=.env.staging uv run python -m poweron all

staging-volyn:
	@test -f .env.staging || (echo "create .env.staging first, see README «Staging»" && exit 1)
	mkdir -p data
	python3 scripts/export_volyn_queues.py data/volyn-staging.jsonl.gz
	ENV_FILE=.env.staging uv run python -m poweron.import_voe < data/volyn-staging.jsonl.gz

backup:
	mkdir -p backups && chmod 700 backups
	docker compose exec -T bot python -c "import sqlite3; sqlite3.connect('/data/poweron.sqlite3').backup(sqlite3.connect('/data/backup.sqlite3'))"
	docker compose cp bot:/data/backup.sqlite3 backups/poweron-$$(date +%Y%m%d-%H%M%S).sqlite3
	docker compose exec -T bot rm /data/backup.sqlite3

# Volyn address → queue catalogue: export on this Mac, import on the server (docs/volyn-notes.md).
sync-volyn:
	VOE_SYNC_TARGET=$(TARGET) scripts/sync_volyn_queues.sh

VOLYN_SYNC_DIR = $(HOME)/.local/share/lyampochka-volyn-sync
# In the main checkout, also when installed from a worktree, which is deleted later.
VOLYN_HISTORY = $(abspath $(shell git rev-parse --path-format=absolute --git-common-dir)/../data/volyn-outages.jsonl.gz)

install-volyn-sync:
	@test -n "$(TARGET)" || (echo "usage: make install-volyn-sync TARGET=user@server" && exit 1)
	@# launchd jobs may not read /Volumes/*, so the job runs copies kept in the home folder.
	mkdir -p $(VOLYN_SYNC_DIR) $(dir $(VOLYN_HISTORY))
	cp scripts/sync_volyn_queues.sh scripts/export_volyn_queues.py \
		scripts/sync_volyn_outages.sh scripts/export_volyn_outages.py $(VOLYN_SYNC_DIR)/
	@set -e; for job in volyn-sync volyn-outages; do \
		sed -e "s|__DIR__|$(VOLYN_SYNC_DIR)|" -e "s|__TARGET__|$(TARGET)|" -e "s|__HOME__|$(HOME)|" \
			-e "s|__HISTORY__|$(VOLYN_HISTORY)|" \
			scripts/$$job.plist.template > ~/Library/LaunchAgents/ua.lyampochka.$$job.plist; \
		launchctl bootout gui/$$(id -u)/ua.lyampochka.$$job 2>/dev/null || true; \
		launchctl bootstrap gui/$$(id -u) ~/Library/LaunchAgents/ua.lyampochka.$$job.plist; \
	done
	@echo "installed: queues every Monday 10:00 (~/Library/Logs/lyampochka-volyn-sync.log),"
	@echo "outages every 5 min (~/Library/Logs/lyampochka-volyn-outages.log)"
	@echo "every outages snapshot is kept in $(VOLYN_HISTORY)"
	@echo "rerun after changing any script: the jobs use the copies in $(VOLYN_SYNC_DIR)"

