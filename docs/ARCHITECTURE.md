# Architecture map

The current shape of the code, for an agent starting a session. Rules live in `CLAUDE.md`, the original Ternopil-only spec in `docs/SPEC.md`, the history and the reasons behind decisions in `docs/PROGRESS.md`. Update this file in the same PR when a flow, a module or a region changes.

## What it does

Users add an address, or (except in Ternopil) just a queue. Each address maps to one or more **subqueues** (`4.1`). The worker polls each subqueue's schedule, stores a new **version** when it changes, and queues pushes and reminders in the **outbox**. The Telegram notifier sends them. Regions: Ternopil (`toe`), Volyn (`voe`), Lviv (`loe`), Dnipropetrovsk (two operators, `dnem` and `cek`, behind one region `dnipro`), Kyiv city (`kem`), Kyiv oblast (`krem`), Khmelnytskyi (`hoe`).

## Flow

```
oblenergo ──fetch──▶ Polling ──version + outbox rows (one transaction)──▶ SQLite
                                                                           │
   Reminders.tick / SubqueueChecker / PlannedWorks / OutagePushes ─outbox─▶│
                                                                           ▼
                        Notifications.dispatch ──▶ TelegramNotifier ──▶ user
```

- `bot` and `worker` are separate roles (`python -m poweron bot|worker|all`), sharing only the DB.
- Worker jobs and their intervals: `src/poweron/worker/runner.py`. Every job is one `repeat(...)` loop; a failure is logged and the loop goes on.
- All wiring (which client serves which region, which service gets which port): `src/poweron/__main__.py`.

## Modules

| Where | What |
|---|---|
| `core/domain/` | pure logic: `models.py` (dataclasses), `schedule.py` (slots → UTC intervals, DST-safe), `diff.py` (change between versions), `providers.py` (region keys) |
| `core/ports.py` | every Protocol (`ScheduleSource`, `CatalogSource`, `Repository`, `Notifier`, …) and the `SourceError` family |
| `core/services/` | one class per job: `polling`, `reminders`, `groups` (`SubqueueChecker`, daily queue re-check), `planned_works`, `current_outages` (the emergency or planned outage on the user's building now, asked live by the bot; an emergency wins; in Volyn also a line being switched, which is never pushed), `outage_pushes` (the same outages pushed once each; Volyn, Lviv and Khmelnytskyi every 5 min, Ternopil every 15), `notifications` (outbox dispatch), `router` (when a watched router is expected to lose power), `districts` (does a day's schedule apply in the address's district; Volyn only), `subscriptions`, `catalog`, `schedules`, `feedback`, `status`, `alerts`, `backups` |
| `adapters/toe_api/` | Ternopil JSON API: schedules, catalogue, planned works, emergency outages, a circuit breaker per endpoint |
| `adapters/voe_api/` | Volyn: archive PNGs decoded from pixels (`image.py`) |
| `adapters/loe_api/` | Lviv: schedule text per group (`schedule.py`) and the catalogue, both live from the oblenergo's APIs |
| `adapters/yasno_api/` | Dnipropetrovsk (two operators) and Kyiv city: schedules and the search-only catalogue from YASNO's JSON API (`client.py`); one `YasnoClient` per `YasnoRegion`, one shared `PacedHttp` |
| `adapters/krem_mirror/` | Kyiv oblast: schedules from a public GitHub mirror of DTEK's site; a file over an hour old counts as a down source unless a mirror run read the oblast within the hour (GitHub's API). No catalogue |
| `adapters/hoe_api/` | Khmelnytskyi: schedules read from the oblenergo's daily prose posts (`schedule.py`), the site's «Перевірити чергу» lookup and the outages on one building (`client.py`) |
| `adapters/paced_http.py` | shared by `voe_api`, `loe_api`, `yasno_api`, `krem_mirror` and `hoe_api`: requests at most once a second (a form POST too), with retries |
| `adapters/db/` | `tables.py`, `repository.py` (`SqlRepository`), `voe_catalog.py` (Volyn `CatalogSource` over the imported table), `voe_outages.py` (Volyn outages snapshot from the Mac), `voe_districts.py` (the districts a day's Volyn schedule is limited to, parsed from the site's notice), Alembic `migrations/` |
| `adapters/telegram/` | `handlers.py` (commands, FSM for the `/add` wizard, rename and feedback), `render.py` (payload → HTML), `keyboards.py`, `texts.py` (all Ukrainian), `notifier.py` |
| `router_status.py` | CLI that prints the owner's `RouterPower` as JSON; `scripts/router_hook.py` on the Mac calls it over ssh and warns Claude Code agents |
| `import_voe.py` | CLI that loads the weekly Volyn address → queue export |
| `import_voe_outages.py` | CLI that swaps the Volyn outages snapshot and the notices about districts, piped from the Mac every 5 min into the running bot container |
| `scripts/` | live probes (`probe*.py`), Volyn export/sync, deploy, simulate, restore, admin one-offs (`list_users`, `add_volyn_address`) |

Import-linter (`pyproject.toml`) enforces it: `core` sees only stdlib and pydantic, and adapters never import each other.

## Invariants that are easy to break

- **Subqueue keys** carry the provider: Ternopil keys are plain (`4.1`), others are prefixed (`voe:6.1`). Use `provider_of`, `plain_subqueue`, `scoped_subqueue` from `providers.py`. A subscription's provider is the prefix of its first queue; there is no `provider` column.
- **Provider vs region**: Dnipropetrovsk has two providers (`dnem`, `cek`: their group names collide) under one region `dnipro` (the button and the catalogue). `region_of` maps a provider to its region; the other regions are their own provider. `REGIONS` in `render.py` is keyed by region, in alphabetical order.
- **Slots**: a `DaySchedule` holds 48 half-hour slots keyed by Kyiv start time (`"00:00"`, `"00:30"`, …) with toe's raw codes: `"1"` OFF, `"0"` ON, `"10"` switching. Every source converts into this shape, and `parse_slots` turns it into intervals.
- **Dedupe keys** use `Subscription.instance_key` (id + creation time), since SQLite reuses deleted ids. A changed key format resends or swallows pushes.
- **Recipients of a change** are subscriptions created before the previous successful poll, so a first load is never pushed as an update.
- **Poll cadence**: every `POLL_INTERVAL_SEC` (5 min); Lviv (`polled_fast` in `worker/runner.py`) in its own loop every minute, since its users expect a change within minutes and the source is one cached text. The heartbeat follows the slow loop only. Both loops share `Polling`'s lock, so a Lviv pass can wait out a slow pass (11–25 s in production). After an unavailable answer `LoeClient` asks again only in 5 min, so a down source does not hold the lock every minute; a single blip costs up to the old 5-min delay.
- **A dead schedule source** alerts the admin two ways: toe's circuit breaker (`API_DOWN`), and for every region `Polling`'s `stale_after` (`SCHEDULE_STALE`: a subqueue failing for 3 poll intervals, the limit `/status` uses, counted from the later of its last poll and its oldest current subscription). Separate kinds, so one does not rate-limit the other. A new region gets the second for free.
- **A stale Volyn outages snapshot** alerts the admin once per gap (`VoeOutagesAge`, `VOE_OUTAGES_STALE`), by the same `VOE_OUTAGES_MAX_AGE` after which the bot hides the snapshot.
- **A Volyn day may apply only in some districts** (`Districts`): the schedule image does not say so, only a line of text on the oblenergo's page, which the Mac sends with the outages. For an address in another district the day is `DayView.spared`: all light, so no reminders, no change pushes and nothing for the router. The schedule itself stays stored per queue. Everything that reads a schedule for a person must go through `Schedules` with the subscription (a push about a change, through `Districts`), never by the queue alone. A notice we cannot read, or one not refreshed for an hour, changes nothing (`VOE_DISTRICTS_UNREADABLE` tells the admin): a wrong guess would silence a whole district.
- **The admin's Reply** finds its user through `feedback_messages` (ref of an admin-side message → user), never through message text. A feedback copy and its header are such messages, and so is the new-user alert: answering it is how the admin writes first. Any message outside a wizard (outside the admin chat) is feedback too: `forward_feedback` is the last handler, so it only gets what no other handler took, with a rate limit apart from the ✉️ button. Wizard state lives in memory, so text typed into a wizard across a deploy arrives as feedback. A reply-keyboard label that changes keeps its old text in `MENU_LABELS` and its handler, since old keyboards stay on phones.
- **An empty day** means «no outages, probably» only where that was seen (`UNPUBLISHED_MEANS_LIGHT`, Ternopil) and only after a successful poll on that day (`Schedules.unpublished`). So a source must raise when it could not read a schedule, never return an empty list.
- **A day under emergency shutdowns** (YASNO, and Kyiv oblast's mirror while it uses its backup source) is a stored version whose slots are `SUSPENDED_DAY`: it replaces the cancelled schedule, and `DayView.suspended` is the only thing a reader needs to check. It has no intervals, so reminders and the router see no events.
- **Outage pushes** (`OutagePushes`) are deduplicated by address + kind + start, never by the source's id or end; rows going on at the same time are one loss of power and one push, an emergency if there is one. `PUSHED_KINDS` says what each region pushes; a region with a `CurrentOutageSource` must be in it. The sources are asked by street with the buildings that matter (`buildings`): Khmelnytskyi's site answers per building, so `CurrentOutages` caches per building and a Khmelnytskyi pass costs a request per subscribed building. Silent at night (22:00–08:00), because the lists lag by hours.
- **A subscription by queue** (`Subscription.by_queue`) has an empty `street_name`, street id 0 and the queue as its building («черга 2.1»). Every job that asks a source about the address must skip it: `SubqueueChecker`, `CurrentOutages`, `OutagePushes` (`tests/services/test_by_queue.py`). `queues_of(region)` lists what can be picked; Ternopil has none, since its API answers only for a real address.
- **The router pilot** (`/router`, `Subscription.watch_router`) is shown only to `Settings.router_pilot`; core does not know about the pilot. `on_powerbank_since` is what the user pressed, not a measurement, and is only set while the router is watched; after 4 hours (`POWERBANK_LIFE`) the powerbank counts as empty and the reminders to switch to it resume, so a forgotten button does not silence them. Its reminders come from `Schedules.outages` (the queues of the address merged, a possible outage counts, whatever `remind_exact` says), not from `queue_events`.
- `core` emits structured payloads; the text is chosen in `render.py`. Old payloads may still sit in the outbox, so a new payload field needs a default when rendered.
- Bot texts are informal «ти», with en dashes in time ranges.

## Adding a region

Worked examples: Volyn (`docs/volyn-notes.md`; imported catalogue, image schedules), Lviv (`docs/lviv-notes.md`; everything live, the closest to a plain new region), Dnipropetrovsk (`docs/dnipro-notes.md`; two operators in one region, a search-only catalogue), Kyiv city (`docs/kyiv-notes.md`; a region that is one city, `Catalog.only_city`, so `/add` does not ask for it), Kyiv oblast (the same notes; no address lookup, so only a queue can be added: no `Catalog` and no `SubqueueChecker` entry) and Khmelnytskyi (`docs/khmelnytskyi-notes.md`; schedules parsed from prose, settlements and streets searched, houses listed).

1. **Research first**: `docs/<region>-notes.md` and a stdlib probe `scripts/probe_<region>.py` (1 request/s, public street names only), with fixtures under `tests/fixtures/`. Find the schedule source, the address → queue source, and whether **the production server** gets an answer (`curl` over ssh). energy.volyn.ua challenges the server with Cloudflare; we never get around such a challenge.
2. `core/domain/providers.py`: a region constant.
3. Adapter `adapters/<region>_api/` implementing `ScheduleSource`. Add it to the independence contract in `pyproject.toml`.
4. A `CatalogSource`: either the region's API (like toe) or an imported table (like Volyn: table + migration, `adapters/db/<region>_catalog.py`, an import CLI, a staleness alert like `VoeCatalogAge`, its own `cache_prefix`). A source that can only search (like YASNO) is a `SearchCatalogSource`: `/add` then asks for the house number as text. One that searches settlements and streets but lists a street's houses (like hoe) is a `StreetSearchCatalogSource`: `/add` shows the houses as buttons, as for a listed catalogue.
5. `__main__.py`: add the region to `Catalog` (bot, keyed by region), `SchedulesByProvider` and `SubqueueChecker` (worker, keyed by provider).
6. Telegram: `REGIONS`, `_site` and `outages_url` (the page of current outages behind the «⚡ Немає світла? Аварійні» button) in `render.py`, plus `REGION_*`, `SITE_*` and `OUTAGES_*` (when that page is not the site itself) in `texts.py`. The region button and the rest of `/add` then work. List the region's queues in `providers.py` (`queues_of`) to offer the choice «За адресою / За чергою»; only a schedule source that ignores the address allows it.
7. Per-region features to decide: `Subscription.has_switching` (Ternopil only, it gates `remind_exact`), planned works (Ternopil only, `PlannedWorks`), the current-outage line in «Що далі» and today's «Графік» (`CurrentOutages`: Ternopil and Lviv from their APIs, Khmelnytskyi per building, Volyn from the Mac's snapshot), and `/status`.
