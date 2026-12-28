# Lyampochka

During scheduled power outages in Ukraine, the question "when will the lights go out today?" comes up several times a day. The answer is on the utility's website, but you have to remember to check it, find your address, and check again when the schedule changes.

Lyampochka ([@lyampochka_bot](https://t.me/lyampochka_bot)) does that for you. You give it your address (or, in most regions, just your queue) once, and it:

- shows the outage schedule for that address;
- lets you know when the schedule has been updated;
- reminds you shortly before the power goes off and before it comes back.

Right now it works for seven regions: Dnipropetrovsk (DTEK and CEK), Khmelnytskyi (Khmelnytskoblenergo), Kyiv city (DTEK), Kyiv oblast (DTEK), Lviv (Lvivoblenergo), Ternopil (Ternopiloblenergo) and Volyn (Volynoblenergo). More regions are next (see [Roadmap](#roadmap)).

## How it's built

The Telegram bot is the first client of a small core called `poweron`. The core knows about addresses, schedules and reminders, but nothing about Telegram, HTTP or databases. Everything external plugs in through a few interfaces:

- `ScheduleSource` / `CatalogSource`: where schedules and addresses come from. Each region is its own adapter, with no changes to the core:
  - Ternopil: the Ternopiloblenergo API (`adapters/toe_api`).
  - Volyn: Volynoblenergo publishes each schedule only as a PNG table. `adapters/voe_api` reads the cell colours straight from the pixels, using a small stdlib PNG decoder (no OCR, no AI). The address → queue table is exported weekly from the utility's website and imported into the bot (`adapters/db/voe_catalog.py`).
  - Subqueue keys are namespaced per region (`4.1` in Ternopil, `voe:6.1` in Volyn), so one table of schedules serves both.
- `Repository`: storage (SQLite through async SQLAlchemy).
- `Notifier` and `Clock`: sending messages and telling the time, so the core can be tested without Telegram or a real clock.

`import-linter` checks these boundaries in CI, and `mypy --strict` runs on the core.

**Stack:** Python (asyncio), aiogram 3, httpx, SQLAlchemy 2 (async) + Alembic, SQLite, pydantic, Docker, GitHub Actions, ruff, mypy, import-linter, pytest.

The utility's API is unofficial and can change without warning. When its format changes or it stops responding, the bot sends me an alert in Telegram, at most once an hour per problem.

The database stores people's addresses, so the nightly backup the bot sends me is encrypted (scrypt + Fernet).

Every push to `main` runs the checks and deploys over SSH. The deploy key on the server can only pull `main` and restart the bot.

With `SENTRY_DSN` set, errors go to [Sentry](https://sentry.io) with their stack traces. To keep addresses and the bot token on the server, the bot sends no local variables and runs none of the HTTP or SQL integrations (their breadcrumbs would carry URLs and queries). A last filter also strips the bot token from every event.

The worker pings [healthchecks.io](https://healthchecks.io) after every poll. If the server or the worker goes down, the pings stop and healthchecks.io alerts me.

The full spec (in Ukrainian) is in [`docs/SPEC.md`](docs/SPEC.md).

## Run it yourself

You'll need Docker and a bot token from [@BotFather](https://t.me/BotFather) (`/newbot`).

```bash
cp .env.example .env   # fill in BOT_TOKEN, ADMIN_CHAT_ID, CONTACT
make up                # build and start in the background
make logs              # watch what's happening
make down              # stop
```

| Variable | What it's for |
| --- | --- |
| `BOT_TOKEN` | the token from BotFather |
| `ADMIN_CHAT_ID` | your own chat id: alerts and `/status` go here. [@userinfobot](https://t.me/userinfobot) will tell you yours |
| `CONTACT` | your email or @username. It goes into the User-Agent, so the utility can reach you if the bot bothers their API |
| `POLL_INTERVAL_SEC` | how often to check for new schedules, 300 seconds by default; Lviv has its own one-minute loop (`FAST_POLL_INTERVAL` in `worker/runner.py`) |

Everything else in `.env.example` works out of the box. Data lives in the `data` Docker volume, and the bot needs about 200 MB of RAM.

For development:

```bash
uv sync
make check   # format, lint, mypy, layer rules, tests
make run     # bot and worker in one process
```

## Staging

A second bot on your own machine, to try a change before it reaches real users. It needs its own token: two processes polling one token fight over updates.

1. Create a test bot in [@BotFather](https://t.me/BotFather) (`/newbot`).
2. Create `.env.staging` (git ignores it). It is read instead of `.env`, never on top of it, so backups, Sentry and the healthcheck stay off unless you set them here:
   ```
   BOT_TOKEN=<the test bot's token>
   ADMIN_CHAT_ID=<your chat id>
   DATABASE_URL=sqlite+aiosqlite:///./data/staging.sqlite3
   CONTACT=<your email or @username>
   ```
3. `make staging` runs bot and worker in one process; migrations run on startup. Press /start in the test bot first, or it cannot message you.
4. Volyn addresses need the catalogue: `make staging-volyn` (from a Ukrainian IP, like `make sync-volyn`).

## Running it on a server

Any always-on VPS works, and no inbound ports are needed because the bot uses long polling. Clone the repo, fill in `.env`, and run `make up`. To update: `git pull && make up` (migrations run on startup).

<details>
<summary>Automatic deploy from GitHub Actions</summary>

After every push to `main`, CI runs `make check` and then the `deploy` job connects over SSH. On the server the deploy key is limited to a single command, so even a leaked key can only deploy what's already in `main`:

```
restrict,command="cd /home/ubuntu/lyampochka-bot && git pull --ff-only -q && exec ./scripts/deploy.sh" ssh-ed25519 AAAA... github-actions-deploy
```

Repository secrets: `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`, `DEPLOY_TARGET` (`ubuntu@<IP>`).
</details>

<details>
<summary>AI review on pull requests</summary>

`.github/workflows/ai-pr-review.yml` reviews a PR when it is opened, reopened or marked ready, and again on a `/ai-review` comment. It runs the `pr-review` skill (`.claude/skills/pr-review/`) through the Claude Agent SDK and posts inline comments for critical findings plus one summary comment. It is advisory and never blocks a merge. The skill and scripts are always taken from the base branch, never from the PR.

Repository secret: `ANTHROPIC_API_KEY`. Optional variable: `AI_REVIEW_MODEL` (default `claude-sonnet-5-5`).
</details>

<details>
<summary>Backups and restoring</summary>

`make backup` writes a consistent copy of the database to `backups/` (even while the bot is running). Backups contain users' addresses, so keep them private.

If `ADMIN_CHAT_ID` and `BACKUP_PASSWORD` are set, the bot also sends an encrypted backup to the admin chat every day around 04:00 Kyiv time. Keep the password in a password manager: without it the backup can't be restored. To restore one:

```bash
uv run python scripts/restore_backup.py poweron-YYYY-MM-DD.sqlite3.enc backups/restored.sqlite3
make down
docker compose run --rm --no-deps -v "$PWD/backups:/backups" bot \
    cp /backups/restored.sqlite3 /data/poweron.sqlite3
make up
```
</details>

<details>
<summary>Volyn queue catalogue (weekly)</summary>

Volynoblenergo's address lookup sits behind a Cloudflare challenge for data-centre IPs, so the server can't query it. Instead a Mac on a Ukrainian connection exports the whole table (~100 requests, ~3 minutes) and pipes it into the bot over SSH:

```bash
make sync-volyn TARGET=ubuntu@<server>          # once, by hand
make install-volyn-sync TARGET=ubuntu@<server>  # every Monday at 10:00 via launchd
```

The same install adds a second launchd job: every 5 minutes the Mac exports the outages going on now in the whole oblast (emergency, planned and line switching, ~10 requests) and pipes them into the running bot container. The bot shows them in «Що далі» and today's «Графік», and ignores a snapshot older than an hour (the Mac asleep or offline). The same job sends the site's notice that the day's schedule applies only in some districts, so addresses elsewhere get no false reminders. Every snapshot is also kept in `data/volyn-outages.jsonl.gz` of the main checkout. Log: `~/Library/Logs/lyampochka-volyn-outages.log`.

The import replaces the catalogue in one transaction. It refuses an export that's much smaller than the stored one (`--force` overrides), and reports the number of changed buildings to the admin chat. The daily queue re-check then tells subscribers whose queue moved. If no import arrives for 10 days, the bot alerts the admin. Details are in [`docs/volyn-notes.md`](docs/volyn-notes.md).
</details>

<details>
<summary>Router and agents (pilot)</summary>

For those who move their router to a powerbank by hand before an outage. `/router` (seen by `ADMIN_CHAT_ID` and the chats in `ROUTER_PILOT_IDS`) turns it on per address: the bot then reminds 10 and 5 minutes before an outage, with a button to confirm the switch, once before the power returns, and once before the powerbank should be empty. The button also works ahead of time; a powerbank is taken to last 4 hours.

`scripts/router_hook.py` passes this on to Claude Code agents on the Mac: 15 and 5 minutes before the router is expected to lose power and once it has, each agent is told to finish the step and not to start anything long. It asks the server over SSH in the background, every 3 minutes at most and only while agents work, for the addresses of `ADMIN_CHAT_ID`. Check the setup with:

```bash
LYAMPOCHKA_SSH=ubuntu@<server> python3 scripts/router_hook.py --check
```

Then add this command to `hooks` in `~/.claude/settings.json`, under both `PreToolUse` (matcher `*`) and `UserPromptSubmit`. Keep the `|| true`: without it a moved script would block every tool call.

```json
{"type": "command", "command": "LYAMPOCHKA_SSH=ubuntu@<server> /usr/bin/python3 <repo>/scripts/router_hook.py 2>/dev/null || true", "timeout": 5}
```
</details>

<details>
<summary>Admin commands</summary>

`/status` works only from `ADMIN_CHAT_ID`: version, number of users and addresses, queued notifications, and for each outage group when the utility was last polled and which day the latest schedule covers. A ⚠️ shows up only if the bot really can't reach the utility. New users are announced in the same chat ("👤 New user: Name @username"); names aren't stored.
</details>

## Roadmap

- Other regional utilities, each as its own adapter next to `toe_api`.
- More clients for the same core, for example a mobile app on top of an HTTP API.

Ideas and bug reports are welcome in Issues.

## License

The code is under the [MIT License](LICENSE). The name «Лямпочка» (Lyampochka) and the bot [@lyampochka_bot](https://t.me/lyampochka_bot) are not covered by it: if you run your own copy, please give it a different name.
