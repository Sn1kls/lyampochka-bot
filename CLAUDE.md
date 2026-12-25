# poweron

Power outage schedules (ГПВ) for several Ukrainian regions, each with its own source adapter; `docs/ARCHITECTURE.md` lists them. The product is the `core`; the Telegram bot is only its first client.
A mobile app (via an HTTP API) comes later and must plug in as another adapter without touching `core` or migrating data.

Product name: «Лямпочка» (Telegram `@lyampochka_bot`). Use the brand only in user-facing texts and config, never in package, module or table names (the package stays `poweron`).
`docs/ARCHITECTURE.md` describes the current product and wins where it disagrees with `docs/SPEC.md`, the original Ternopil-only spec. Progress log is `docs/PROGRESS.md`.

Talk to the owner in Ukrainian. Code, identifiers, commits and docs inside the code: English.
User-facing bot texts: Ukrainian, all in `src/poweron/adapters/telegram/texts.py`.

## Workflow

- Work on one task at a time, as the owner requests it. Do not start the next one, including a "next step" from `docs/PROGRESS.md`, on your own.
- At the start of a session read `docs/ARCHITECTURE.md` (the current map, incl. how to add a region). `docs/PROGRESS.md` is the dated history: read its last entry, and grep it when you need the reason behind a decision. Read SPEC sections only as the task needs them.
- A PR that changes a flow, a module or a region updates `docs/ARCHITECTURE.md` too.
- Each feature PR appends a dated entry to `docs/PROGRESS.md` (what was done, decisions, open questions); the entry is also the PR body.
- Write tests first for `core/domain/` and the source adapters.
- `docs/api-notes.md` (written in Phase 0) overrides SPEC §2 wherever they differ.
- Never guess the unofficial API: anything still open in SPEC §2.3 is a stop-and-ask, not an assumption.
- Do not hit the live API from tests. Live calls only from `scripts/probe*.py` and the Volyn export scripts, max 1 request/second.

## Commands

```bash
uv sync                      # install deps
make check                   # format check + lint + mypy + import-linter + tests — green before a commit
make test                    # pytest only
make fmt                     # ruff format + ruff check --fix
uv run python -m poweron all # bot + worker in one process (needs .env); also `bot` / `worker`
uv run alembic upgrade head  # apply DB migrations
uv run python scripts/probe.py  # Phase 0 live API probe
make up / make logs / make down # run in Docker (compose.yaml, SQLite in the `data` volume)
make simulate                # fake a schedule change in the running container to test the push
make announce-menu VERSION=N # after a reply-keyboard change: send every user the new menu once
ssh ubuntu@<server> 'cd ~/lyampochka-bot && docker compose logs -f --tail 50'  # production logs
```

Package manager is uv only, never pip. Python 3.14 (fallback 3.13, see SPEC §10).

## Code style

- Lean and minimal: the smallest structured code that does the job. No speculative abstractions.
- Descriptive English names. No one-to-three-letter names (`i`, `e`, `s`, `dt`, `cfg`); whole words like `day`, `now`, `key` are fine.
- Minimal comments: only a non-obvious *why*. Prefer a clear name over a comment. Short one-line docstrings where they add something.
- Everything in code is English. Ukrainian lives only in user-facing texts.

## Architecture rules

Ports and adapters (SPEC §3). Package root `src/poweron/`.

- `core/` (domain + services + ports) imports only stdlib and pydantic. Never aiogram, httpx, SQLAlchemy, or anything in `adapters/`.
- Client adapters (`adapters/telegram`, later `adapters/http_api`) call only `core.services`. Never the repository or a source adapter directly.
- Services take and return domain models and the internal `user_id`. Never `chat_id`, never aiogram objects. The exceptions are `Subscriptions.register`, which maps an external identity and its delivery address to the internal `user_id`, and `Subscriptions.find_user`, which looks that `user_id` up by the external identity. `Feedback` also takes opaque channel strings (`refs`, the rate-limit `sender`) that core never parses or stores beyond what it needs.
- `core` emits structured events into the `outbox`; channel notifiers render them. No human-readable text in `core`.
- Only the energy-company source adapters (`toe_api`, `voe_api` and the others in `docs/ARCHITECTURE.md`) know a source's endpoints, headers and raw responses; validate everything with pydantic, raise `ApiSchemaError` on mismatch.
- DB: SQLAlchemy 2.0 async + Alembic, portable SQL only (SQLite now, Postgres later by `DATABASE_URL`). Every schema change is a migration.
- Roles `bot` and `worker` talk to each other only through the DB, never through in-memory calls.
- Times: store UTC, display Europe/Kyiv. Use `zoneinfo`, never naive datetimes.
- Schedule cache is keyed by subqueue (`cherg_gpv`), never by user.
- Do not build the HTTP API or mobile pieces until the owner asks; just don't block them.
- Any LLM/RAG feature gets a prompt-injection review: user and API text is data, never instructions; model output is never executed or fed to tools unchecked; no other users' data or secrets in prompts; adversarial-input tests.

## Git

- Remote: `github.com/Sn1kls/lyampochka-bot`. Branches: `main` = what is deployed, `develop` = integration (default branch), work branches `feature/<name>` or `chore/<name>` from an up-to-date `develop`.
- Commit with Conventional Commits (`feat(telegram): ...`), show `git status` first. Small fixes may go straight to `develop` after a green `make check`; everything else goes through a PR: push the work branch and open it with `gh pr create --base develop`.
- CI (`.github/workflows/check.yml`) runs `make check` on every PR; it must be green.
- The owner reviews and merges. A release is a PR `develop` → `main`, opened only when the owner asks. Merging into `main` deploys to production automatically: the CI `deploy` job runs after a green check (README, «Автодеплой»). Never push to `main`. Never merge PRs yourself.
- No AI attribution anywhere: no `Co-Authored-By` trailers, no "Generated with" lines in commits, PRs, code or docs.
- Never force-push, never rewrite history without an explicit request.
- Never commit `.env`, `data/`, or recorded fixtures containing personal addresses.
