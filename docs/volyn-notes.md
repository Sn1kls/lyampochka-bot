# Volynoblenergo: research notes

Status: **built** (2026-11-08, branch `feature/volyn-oblast`).
- Schedules: the PNG images from the inneti API, decoded from pixels on the server (see "Schedule images").
- Address → queue: exported weekly on the owner's Mac and imported into the bot (see "Weekly catalogue").
- Current outages (emergency and planned): exported every 5 minutes on the owner's Mac (see "Outages snapshot"). These two parts need a Ukrainian IP.
- First researched 2026-10-18 and postponed. Reopened 2026-11-08: the owner lives in Ківерці (Volyn oblast) now and wants schedules for the whole oblast.

## Sources checked

| Source | Usable? | Why |
|---|---|---|
| Schedule form on energy.volyn.ua (`hrafik-vidkliuchen/`) | yes, the only live source | server-rendered PHP, HTML answers |
| Queue lookup on energy.volyn.ua (`cherga/`) | yes | HTML table, address → queue, works with no outages |
| Current outages on energy.volyn.ua (`chomu-nemaie-elektropostachannia/`) | yes, but not from the server | per-building outages with type, reason, start and expected end (see "Current outages page"); Cloudflare like the rest of the site |
| `api-voe-poweron.inneti.net/api` (same platform as Ternopil's API) | no | cut down: archive images and accidents only |
| Telegram channel `@energy_volyn_official` | no | free-text posts about changes, not full schedules; abandoned since 2024-10-18 (NCCC restricted Telegram for state bodies) |
| Viber bot `viber://pa?chatURI=botvoe`, cabinets `ok.prosvitlo.com`, `kabinet.prosvitlo.com` | no | need a personal account number |
| data.gov.ua | no | no Volynoblenergo outage dataset found (2026-11-26) |
| Third-party Telegram bots (`@SvitloOkBot`, `@Volin_Oblenergo_grafikybot`, …) | no | unofficial, unknown sources |

## Schedule form (`hrafik-vidkliuchen/`)

- Page: `https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/hrafik-vidkliuchen/`.
  - The page says the data refreshes every 60 minutes and shows «Оновлено: DD-MM-YYYY HH:MM». The stamp moves hourly.
- Search: `POST …/hrafik-vidkliuchen/pagephp.php`, form-encoded:
  - `formGpvDate`: `YYYY-MM-DD`; the `<select>` offers only today and tomorrow;
  - `formCity`: required, free text, name only (no «м.», «с.»), case-insensitive;
  - `formStreet`: optional, free text, name only (no «вул.», «пр.»);
  - `searchForm=searchFromForm`.
- **Session.** The search needs a PHP session.
  - GET the form page first; it sets `PHPSESSID` (and Cloudflare's `__cf_bm`). Then POST with those cookies.
  - One session serves **one** search. A second POST on the same session, or a POST with no session, gets a page with «Повернутись до форми пошуку» and no result (fixture `voe_gpv_no_session.html`).
  - So every search costs two requests: GET form + POST.
- Answers seen so far (no outages in Volyn on 2026-11-08 and 2026-11-09):
  - «Фільтр: Нас. пункт <city> Очистити» + «Вибраної адреси у графіках не знайдено.» (fixture `voe_gpv_not_found.html`; checked for Луцьк and Ківерці).
  - The response is a full HTML page (~40 KB); without results it has no `<table>`.
- Not seen yet: a page with an actual schedule.

## Queue lookup (`cherga/`)

- Page: `https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/cherga/`.
- `POST …/cherga/` with `formCity` + `formStreet`, both required. No session needed.
- Answer: an HTML table (fixtures `voe_cherga_kivertsi_nezalezhnosti.html`, `voe_cherga_lutsk_lesi_ukrainky.html`):

  | Район | Нас. пункт | Вулиця | Будинок | Черга у ГПВ | Черга у ГАВ |
  |---|---|---|---|---|---|
  | Луцький | Ківерці | Незалежності | 1, 1А, 2, 3, 3А, 4, 6 | 6.1 | Не залучено |

- Queues are `1.1`-style subqueues, like Ternopil. ГПВ (hourly schedules) has queues 1–6; ГАВ (emergency schedules) has 1–10.
- «Не залучено» = the address is not in the schedules (critical infrastructure etc.), like Ternopil's «Не входить».
- «Будинок» is a comma-separated list per row, with mixed case and spaces (`22 а`, `14а`, `3А`) and a `<>` placeholder.
  - One building can appear in several rows (Незалежності 19, 26, 29).
  - All rows in the sample have the same queue, so a building with two queues was not seen.
- No match: the page has the filter line and «…не знайдено» and no table (fixture `voe_cherga_none.html`).
- The site says the queue of an address is fixed from 1 October to 1 October (the yearly schedule approval).
- Both fields match substrings, and results are not capped:
  - `Ківерці` / `а` → 441 rows, 93 streets;
  - `Ківерц` / `Незалежн` → 16 rows;
  - `а` / `Незалежності` → 579 rows in 90 settlements.
- So the whole oblast's address → queue table can be exported from a Ukrainian IP: discover settlements, then query each settlement by vowels at 1 req/s.
- The «Черга у ГАВ» column holds a number (e.g. `8`) or «Не залучено».
- Full export (`scripts/export_volyn_queues.py`, 2026-11-08):
  - 100 requests (10 × 10 vowels), 195 s;
  - single responses up to ~1.9 MB / 0.7 s (`а` / `а`: 11 111 rows);
  - result: 1046 settlements in 4 districts, 257 153 unique buildings, 824 KB gzip;
  - 1470 buildings have 2 queues, 41 have 3–4;
  - 573 buildings have «Не залучено» in one row and a queue in another, so they count as in the queue;
  - 13 995 buildings are «Не залучено» only;
  - 54 settlement names repeat across districts, so the district is shown next to them.

## Outages snapshot (every 5 min)

- `scripts/export_volyn_outages.py` (stdlib, reuses the table parser and building names of the queue export): one request per vowel, 1.5 s apart, ~18 s, ~90 KB of JSON.
  - Keeps «Аварійне вимкнення» and «Планове вимкнення»; «Застосування ГПВ/ГАВ» is the schedule the bot shows anyway. An unknown type is skipped with a warning. The type is read with Latin lookalikes replaced: on 2026-11-30 the site wrote «Аварiйне вимкнення» with a Latin «i», and 1326 rows over 8 runs were lost.
  - «Оперативне перемиканя» (the site's spelling) is the kind `switching`: the bot shows it in «Що далі» and today's «Графік» when there is no outage, and never pushes it. It is shown while listed, also past its expected end, from a snapshot at most 15 minutes old.
    - The oblenergo's own words, retold by a news site in January 2025: consumers are moved to another line and lose power for 1–10 minutes, mostly at night, before a repair or to bring power back after an accident.
    - On the site, 2026-11-26 to 2026-12-28 (from the Mac's log, which had only counts): 51 waves on 25 days, 13 of them over 100 lines (a row repeats for every vowel its settlement has). 22 stayed for over 30 minutes, only 7 surely for less than 20. On 2026-12-28 at 13:43 about 2440 lines disappeared while the outages grew by 2273, so some may turn into emergencies.
  - Every snapshot, all kinds, is added to the day's file in `data/volyn-outages/` of the main checkout (`VOLYN_HISTORY`), to see how long a switching lasts and what it turns into. About 30 KB for 900 rows.
    - The disk is external. The job's `/bin/sh` and the system Python may not write there («Operation not permitted»), Homebrew's Python may (checked with a launchd job on 2026-12-28). If that changes, or the disk does not answer in 20 s, the log says «history not written» and the export goes on.
  - A page that is neither a table nor «вимкнень не знайдено» stops the export, so a changed layout never looks like a quiet oblast.
  - A row whose buildings are only `<>` is dropped: `<>` is the site's placeholder, and an empty list would mean "the whole street".
  - A row without both start and expected end is skipped with a warning, except a switching that has a start; the reason is cut to 256 characters.
- `scripts/sync_volyn_outages.sh`: export, then `ssh … docker compose exec -T bot python -m poweron.import_voe_outages < file`. `exec` into the running container, not `run --rm`, so the 1 GB server does not start a container every 5 minutes. A failed export sends nothing.
- `make install-volyn-sync` installs it next to the weekly job: launchd `StartInterval` 300 s, log `~/Library/Logs/lyampochka-volyn-outages.log`.
- Import (`adapters/db/voe_outages.py`): each row is validated with pydantic; an invalid row is skipped and counted, while a file that is not a snapshot or has only invalid rows is refused and logged as an error; Kyiv wall clock becomes UTC, names become the `voe_buildings` crc32 ids, and the `voe_outages` table and its time (`voe_outages:snapshot` in `catalog_cache`, outside the `voe:` prefix the weekly import clears) are swapped in one transaction.
- `VoeOutages` serves both `emergency_outages` and `planned_works` from the snapshot and returns nothing once it is older than an hour.
- Checked on 2026-11-26: the 100 Ківерці streets on the outages page all match the catalogue names; a live export had 321 rows (17 emergency, 304 planned).

## Districts the schedule is limited to (2026-12-28)

- The oblenergo may apply a day's schedule only in some districts. The image is the same for everyone and does not say so; the only source is a line on `hrafik-vidkliuchen/` (`<p class="text-danger">`, fixture `voe_schedule_page_districts.html`):

  > 28.12.2026 будуть застосовуватись заходи обмеження споживання лише у Камінь-Каширському та Ковельському районах Волинської області (для інших районів області без обмежень).

- Checked at 18:25 that day, while 1.1–3.2 were off by the image: «Застосування ГПВ» listed 6216 of 17 818 buildings of queue 2.1, all in those two districts; 0 of 5311 in Луцький, 0 of 1998 in Володимирський. On 2026-11-26 Луцьк did have such rows, so the district is not simply missing from the list.
- The page is behind the same Cloudflare challenge, so the Mac reads it with the outages (one more GET per run) and sends as `notices` the lines that mention a «район», plus those that may cancel such a line: red ones (`text-danger`), «по всій області», and ones about limits that start with a date; `null` when the page could not be read.
- Parsing is on the server (`adapters/db/voe_districts.py`), so a new wording needs only a deploy. Only this one wording has been seen, so every word must be a known one. Anything else (hours, «крім», «знято», a town, an unknown district) is not guessed: the schedule stays for everyone, even if another notice on the page is clear, and the admin gets the text.
- The page may already show tomorrow's notice, so notices about days ahead keep today's districts; a page with no notice about districts lifts them.
- The catalogue spells «Володимирcький» with a Latin «c», and its ids are derived from that spelling, so names are compared normalised and never corrected.

## Current outages (`chomu-nemaie-elektropostachannia/`), 2026-11-24

- Page: `https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/chomu-nemaie-elektropostachannia/`.
- Per-address list of outages happening now, by NKREKP resolution No. 349. Types: planned, emergency, schedules (ГПВ/ГАВ).
- The page says the data refreshes every 30 minutes, but its stamp «Оновлено: DD-MM-YYYY HH:MM» moved every 5 (17:35, 17:40 on 2026-12-17).
- A large accident on 2026-12-17: start 17:12, not in the 17:16 export, in the 17:31 one (836 street rows, 62 settlements, promised end 23:14). In Ківерці it listed most houses of queues 1.1 and 6.1 and 112 of 1904 in 2.1, though a 2.1 user had no power either; the 2.1 block had been moved from 17:00 to 18:00 at 16:53.
- Search: settlement (required) + street (optional), names without «с.», «вул.», case-insensitive. The form posts to the page itself, see "Current outages page" below.
- A result seen by the owner on 2026-11-24 (from the Mac):

  | Район | Нас. пункт | Вулиця | Будинок | Тип | Причина | Дата та час відключення | Дата орієнтовного відновлення |
  |---|---|---|---|---|---|---|---|
  | Луцький | Ківерці | Сагайдачного | 1, 2, 3, …, 36, 6А, <> | Аварійне вимкнення | Аварійний випадок в мережах | 2026-11-24 13:13 | 2026-11-24 19:00 |

  - «Будинок» is the same messy comma list as in `cherga/` (`22,,`, `<>`).
  - Times are Kyiv local, `YYYY-MM-DD HH:MM`; the restore time is an estimate.
- Not reachable from the production server (Cloudflare, see "Server access").
- **The inneti API does not serve it** (probed 2026-11-24 13:35 Kyiv, `probe_volyn.py api`, while the Ківерці outage above was live on the site):
  - `pw_accidents?page=1`, `pw_accident_planeds?page=1`, `pw_streets?page=1`: all 200 with `hydra:totalItems: 0`, unfiltered.
  - Their filters match Ternopil's (`city.id`, `street.id`, `otg.id`, `typeOff`, `switchSubReason`, `customFilter`), but the tables are empty, like `pw_cities`.
  - So the site's outage page is fed from somewhere else, and it is reachable only through energy.volyn.ua (Cloudflare).

## inneti API (`api-voe-poweron.inneti.net/api`)

- The archive page (`hrafik-vidkliuchen-arc/`) embeds `https://voe-poweron.inneti.net/schedule_arhiv`. It is the same «Чому немає світла?» platform as Ternopil's `poweron.toe.com.ua`.
- The Volyn backend exposes much less than Ternopil's:
  - `archive_gpv_graphs?dateGraph[after]=…&dateGraph[before]=…` → a PNG image per day (`imageUrl.contentUrl`, e.g. `/media/2026/01/…_GPV.png`), no slot data. 23 items for 14–16 Jan 2026.
  - `options` → 200 (sync timestamps).
  - `pw_cities` → 200 but empty.
  - `a_gpv_g`, `pw-accounts/building-names`, `schedule_queues` → 404. `/api` redirects to a login page; `/api/docs.jsonld` → 404.
- The site bundle (`static/js/main.0e0fcca0.js`) calls only: `archive_gpv_graphs`, `pw_streets`, `pw_accidents`, `pw_accident_planeds`, the `*_histories` endpoints, `options`, `nek_command`, `healthcheck`.
- So `ToeClient` cannot be reused for Volyn.

## Schedule images: the usable live source (2026-11-08)

- The "archive" is effectively a live feed:
  - every revision of a day's schedule becomes a new `archive_gpv_graphs` item within minutes;
  - tomorrow's schedule appears the evening before;
  - on 14–16 Jan 2026 there were 23 items, 3–7 revisions per day.
- Query: `GET /api/archive_gpv_graphs?page=1&dateGraph[after]=YYYY-MM-DDT00:00:00+02:00Z&dateGraph[before]=YYYY-MM-DDT00:00:00+02:00Z`.
  - 30 items per page; 616 items in total from 02.12.2025 to 19.10.2026.
  - A malformed date makes the server ignore the filter and return everything.
  - Item fields: `dateGraph` (the day), `dateCreate` (publication time) and `imageUrl.contentUrl` (`/media/YYYY/MM/<id>_GPV.png`, served by the API host). `imageMobileUrl` is the same file.
  - The current schedule of a day = the item with the newest `dateCreate` for that `dateGraph`.
- **Both the API and the images answer the production server (200).** No Cloudflare challenge there.
- The image is machine-drawn and identical in every sample (Dec 2025, Jan, Feb, Mar, Oct 2026):
  - PNG, 1750 × 2250, 8-bit RGB, ~130 KB;
  - title «ГПВ на DD.MM.YYYY» and «Інформація станом на HH:MM DD.MM.YYYY»;
  - two grids, 00:00–12:00 and 12:00–24:00: 12 rows (subqueues 1.1 … 6.2) × 24 half-hour cells, separated by white lines;
  - only two cell colours: `(185, 200, 215)` «наявне електропостачання» = ON and `(68, 110, 155)` «відсутнє електропостачання» = OFF. The time header row has the OFF colour too;
  - no "switching" colour.
- Decoding needs no AI:
  - find the grid from the white lines;
  - drop the header row of each half;
  - read the colour at the centre of each of the 12 × 48 cells;
  - any other colour or a different grid size → `ApiSchemaError`.
- A prototype decoded 16.01.2026 correctly: checked by eye for 1.1, 1.2, 3.2 and 6.1, including blocks across noon. An all-ON day (12.02.2026, outages cancelled) decodes as empty.
- A vision LLM is not needed and would be worse here: it costs money, it is not deterministic, and it needs a prompt-injection review.
- The address → queue lookup (`cherga/`) is still only on energy.volyn.ua, which the server cannot reach.

## Current outages page (`chomu-nemaie-elektropostachannia/`)

Looked at from the owner's Mac on 2026-11-26 ~11:40 (fixtures `voe_outages_lutsk.html`, `voe_outages_none.html`).

- Page: `https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/chomu-nemaie-elektropostachannia/`.
  - Says the data refreshes every 30 minutes, with «Оновлено: DD-MM-YYYY HH:MM».
  - Published under NEURC resolution No. 349 (26.03.2022): settlement, street, buildings and the kind of outage are public on purpose.
- Search: `POST` to the page itself, form-encoded `formCity` (required) + `formStreet` (optional). No session, no hidden fields (like `cherga/`).
- `formCity` matches a substring: «Луцьк» also returns «Прилуцьке». «а» returned 606 rows in 97 settlements of 4 districts (248 KB, 0.3 s).
  - Not capped and not paged: Цумань has 35 rows both inside the «а» answer and asked directly.
- Answer: one `<table>` (all on one HTML line), a header row, then rows of 7 cells:

  | Район | Нас. пункт | Вулиця | Будинок | Тип | Причина | Дата та час відключення / Дата орієнтовного відновлення |
  |---|---|---|---|---|---|---|
  | Луцький | Луцьк | Андрія Марцинюка | 1, 3, 9 | Аварійне вимкнення | Аварійний випадок в мережах | `2026-11-26 10:10<hr …>2026-11-26 16:00` |

  - «Будинок» is a comma-separated list like in `cherga/`, including the `<>` placeholder.
  - The last cell holds start and expected end, `YYYY-MM-DD HH:MM` each, split by an `<hr>`.
  - Type / reason pairs seen: «Аварійне вимкнення» / «Аварійний випадок в мережах», «Планове вимкнення» / «Планові ремонтні роботи», «Застосування ГПВ» / «Встановлено ліміт споживання» (the hourly schedule being applied; its end is the end of the schedule block).
- No outages: the filter line and «За вашим запитом станом на DD-MM-YYYY HH:MM вимкнень не знайдено.», no table.
- Observed on 26–27 Nov (95 snapshots, ~30 h): no start or end of a listed row ever moved and no row came back, so street + kind + start is a safe key. Some planned rows changed their list of buildings. Planned rows appear ~17 min after the start (median). **Emergency rows appear late**: about a third of the incidents within 40 min, the rest after 1–4 h; the promised end is then ~1 h 45 min ahead, yet a row stays listed only ~30 min (median).

## Server access

- From the production VM (Oracle Cloud, Stockholm) every energy.volyn.ua page answers **403** with a Cloudflare «Just a moment...» challenge (checked with an honest User-Agent).
- From the owner's Mac (residential Ukrainian IP) every page answers 200.
- The toe API still answers the server (200).
- **We do not try to get around the challenge** (no fake browser User-Agent, no challenge solvers, no proxies picked to evade it).
- Ways forward, for the owner to choose:
  1. Ask Volynoblenergo to open the inneti API for schedules (like Ternopil) or to allow the server's IP. Contacts: call center 0 800 21 01 31; the site's «Повідомити про розбіжності у графіку» form.
  2. Fetch Volyn data from a device in Ukraine (Mac, Raspberry Pi) and pass it to the bot. Needs an HTTP endpoint in the bot. Weakness: the device loses power during outages, exactly when schedules matter.
  3. Move the whole bot to hosting the site does not challenge. Unknown which hosting passes; not tested.
- 2026-11-24: the owner emailed `kanc@energy.volyn.ua` asking for option 1: fill `pw_accidents` / `pw_accident_planeds` in the inneti API, or allow the server IP. No answer yet.
- 2026-11-26: rechecked from the server: energy.volyn.ua still 403 «Just a moment...»; inneti `pw_accidents`, `pw_accident_planeds`, `pw_cities` still `totalItems: 0`.
- 2026-11-26: the challenge also covers `robots.txt` and `favicon.ico` for the server (`cf-mitigated: challenge`), so the rule is per IP, not per page. `robots.txt` (from the Mac) is `Allow: /`.
  - Through a VPN exit in Germany: 403 too. A Ukrainian VPN exit could not be tested (the tunnel did not carry the traffic). Whether a Ukrainian data-centre IP passes is still unknown; only a test from such a server answers it.
  - 2026-12-15: the Mac got the same challenge through a VPN exit in Canada (`cf-ray …-YVR`), so the outages job failed and the bot showed no current Volyn outages. The job needs the Mac's own Ukrainian connection.
  - 2026-12-16: fixed in the VPN app, not in code: ClearVPN → Settings → Split tunneling, `energy.volyn.ua` set to «Bypass VPN» (works only with its Hysteria2 protocol, so WireGuard breaks the job again). Binding the export's socket to Wi-Fi (`IP_BOUND_IF`) did not help: with WireGuard the connection still left through the tunnel.
  - 2026-12-17: a work VPN (OpenVPN, exit in Germany) broke the job again: 403. Here binding does help, so both exports now bind to the Mac's own interface (`own_interface`: the first default route that is not a tunnel). With the VPN on, the site answered 200 and the job delivered. ClearVPN with WireGuard still needs its own bypass.
- 2026-11-26: a real headless Chromium (Playwright 1.49, honest `HeadlessChrome` UA, no stealth) on the server stayed on «Just a moment...» for 30 s; the page holds a Turnstile challenge, and no `cf_clearance` was issued (only `__cf_bm`). Getting further would need stealth or a captcha solver, which we do not do.
- 2026-11-26: the other Volyn hosts answer the server (200, no challenge): `ok.prosvitlo.com` (the household consumer cabinet, login only), `kabinet.prosvitlo.com` (ASTOR8: service centre, connections, contractors; its only outage screen, «Заявки на вимкнення», is for contractors), and the inneti API. None has public outage data.
  - Also: the server has 954 MB of RAM, too little to run Chromium next to the bot regularly anyway.

## Probe

- `scripts/probe_volyn.py`: stdlib only, sequential, at most 1 request/second, public street names only.
- Saves raw HTML to `tests/fixtures/voe_*.html`.
- When a schedule search answers anything other than «не знайдено», it saves that page as `voe_gpv_<day>_<city>.html` for the parser.

## What is still unknown

- The schedule result format: whether results are per address or per queue, and how hours, half-hours and "switching" are shown.
- Whether the server can be given access (see "Server access").

## How it is built

- `adapters/voe_api`: `VoeClient` (`ScheduleSource`).
  - It reads the archive list for today and tomorrow, takes the newest revision per day, and decodes the image (stdlib PNG reader + grid scan, ~1.3 s, in a thread).
  - The list is cached for 60 s, so one poll pass over 12 subqueues costs one list request; decoded images are cached by URL.
  - Slots use toe's raw codes ("1" OFF, "0" ON). The image has no "switching" colour.
- Subqueue keys are namespaced: `voe:6.1` (`core/domain/providers.py`). Ternopil keys stay plain, so no stored data moved.
  - A subscription's region is the prefix of its queues (`Subscription.provider`); every subscription has at least one queue.
  - `SchedulesByProvider` routes polling; `SubqueueChecker` takes one catalogue per region; planned works are Ternopil-only.
- `voe_buildings` table (migration `5c2d8e4f1a90`) + `adapters/db/voe_catalog.py`: `VoeCatalog` is the Volyn `CatalogSource`.
  - Ids are crc32 of the names (31 bits), so they stay the same across imports and the daily queue re-check finds the building again.
  - «Не залучено» rows are stored with no queue; a building with a queue in another row counts as in that queue.
- `/add` starts with a region button; the rest of the wizard is shared.

## Weekly catalogue

- `scripts/export_volyn_queues.py`: 10 × 10 vowel grid over the lookup, 1.5 s between requests, ~3 min.
  - Building names are unified: «22 а», «22-а» and «22A» (Latin) all become «22А».
  - Output: gzip JSON Lines, ~0.8 MB.
- `scripts/sync_volyn_queues.sh`: export, then `ssh … docker compose run --rm --no-deps -T bot python -m poweron.import_voe < file`.
  - `make sync-volyn TARGET=…` runs it once.
  - `make install-volyn-sync TARGET=…` installs a launchd job: Mondays 10:00, run on wake if missed, log in `~/Library/Logs/lyampochka-volyn-sync.log`.
  - macOS does not let launchd jobs read external volumes (`/Volumes/SSD`: «Operation not permitted», exit 126). So the install copies `sync_volyn_queues.sh` and the stdlib-only `export_volyn_queues.py` to `~/.local/share/lyampochka-volyn-sync/`, and the job runs those copies. Rerun the install after changing either script.
  - Checked on 2026-11-08 with `launchctl kickstart`: exit 0, 204 s, «257035 buildings (was 257035), 0 changed».
- Import:
  - one transaction (~2 s on the Mac for 257 k rows); SQLite's busy timeout is raised to 30 s so the bot waits instead of failing;
  - refused below 80 % of the stored buildings unless `--force`;
  - a row with an empty or over-long name is skipped and counted, so one odd address does not block every import; a file not in the export format is refused;
  - the cached Volyn lists (`voe:*` in `catalog_cache`) are dropped in the same transaction, so the wizard sees the new catalogue at once;
  - the settlement list is stored with the import (`voe:settlements`): listing it from the buildings reads the whole table, up to 19 s from a cold disk;
  - runs as `python -m poweron.import_voe` in a short-lived container (`docker compose run --rm`), without aiogram: peak ~310 MB, was ~700 MB;
  - reports «N buildings (was M), K changed, S rows skipped» to stdout and, if anything changed, to the admin chat.
- `VoeCatalogAge`: a daily admin alert when there was no import yet or the last one is older than 10 days.
- `VoeOutagesAge`: one admin alert per gap when the outages snapshot is over an hour old (the bot hides it from then on). Quiet 22:00–08:00 Kyiv; a gap still open at 08:00 is reported then. A worker restart during a gap repeats the alert.
- The database grows by ~29 MB with the catalogue. The nightly backup goes to Telegram, whose bot upload limit is 50 MB; it is compressed since 2026-12-13 (a database this size gives a file of ~7 MB).
