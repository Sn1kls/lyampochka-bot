# Kyiv: research notes

Status: **both are built** (2026-12-17): the city on `feature/kyiv`, the oblast on `feature/kyiv-oblast`.

## Kyiv city

YASNO's public API, the one Dnipropetrovsk uses (`docs/dnipro-notes.md` has the format, the limits and the endpoints), region `25` «Київ», one operator: `902`, DTEK Kyiv Grids. Checked on 2026-12-17 with `scripts/probe_kyiv.py`.

- **Schedules**: 60 groups `1.1` … `60.1` in one 27 KB answer, on the 30-minute grid. The production server gets it (200, JSON). The catalogue was checked from the Mac only.
- **No city level**: `hasCities` is false, `cities` answers `[]`, and `streets`, `houses` and `group` work without `cityId`.
- Inputs of one house can be in different groups: Khreshchatyk 4 is in `1.1` and `20.1`.
- Names carry the district when they repeat: «вул. Шевченка Тараса (Троєщина)». Surnames come first («Українки Лесі»), with a few exceptions («майдан Лесі Українки»).
- `www.dtek-kem.com.ua` (DTEK's own site) is behind a bot check; the bot only links to it.

How it is built:

- Provider and region `kem`, shown as «Київ (місто)», since the oblast is a button of its own.
- `YasnoClient` takes a `YasnoRegion`. `KYIV_REGION` has one operator, so its item ids are YASNO's own, and an `only_city`, so no `cityId` is sent. Both clients share one `PacedHttp`: one host, one request a second.
- `Catalog.only_city`: `/add` goes from the region button straight to the street.
- A two-word street is searched in both word orders, and `Catalog` accepts the typed words in any order. This is one more request per operator, for Dnipropetrovsk too.

Known limits:

- Names of three or more words are searched only as typed: «Гетьмана Павла Скоропадського» misses «Скоропадського Павла Гетьмана»; the surname alone finds it.
- A street type typed in full («бульвар Шевченка») finds nothing, as everywhere: only short prefixes are dropped.
- The rest as for Dnipropetrovsk: 20 items per search, no outages by building, no planned works, `EmergencyShutdowns` first seen live on 2026-12-22 (`docs/dnipro-notes.md`).

## Kyiv oblast

DTEK Kyiv Regional Grids (KREM). Not in YASNO: its region list has only Kyiv and Dnipro. Other operators in the oblast were not checked.

| Source | Schedules | Address → queue | State on 2026-12-17 |
|---|---|---|---|
| `www.dtek-krem.com.ua/ua/shutdowns` | yes | yes | an Incapsula JS challenge for the Mac and the production server |
| `POST www.dtek-krem.com.ua/ua/ajax` | yes | yes | the Mac only, see below |
| `github.com/uapowerguardkit/outage-data-ua`, `data/kyiv-region.json` | yes, 12 groups `GPV1.1` … `GPV6.2`, a commit about every 5 min | no | works; its Kyiv city file matched YASNO in all 60 groups that day. It reads DTEK's site with a headless browser, i.e. passes the challenge we do not |

`/ua/ajax` on 2026-12-17:

- A bare `curl/8` POST got Incapsula's «Request unsuccessful» from the Mac and from the production server.
- With the bot's own User-Agent, the page's `X-Requested-With`, `Origin` and `Referer`, cookies kept and a CSRF token built from the `_csrf-dtek-krem` cookie (the first POST answers 400 and sets it), as the Home Assistant integration `NetZhizni/ha-dtek-krem-outages` does:
  - **from the Mac it works**: `getStreets` gives 1188 settlements with their streets (790 KB); `getHomeNum` gives a street's houses, each with its queue (`sub_type_reason`: `GPV5.2`) and current outage, and the schedules of all groups;
  - **from the production server: an Incapsula JS challenge** on the first request. We stop there.
- So the bot itself cannot look an address up. An export from the Mac (as for Volyn) would take one request per street, for the whole oblast thousands of them; not decided.

How it is built:

- Provider and region `krem`, shown as «Київська».
- **The queue is picked by hand** (owner's decision): `/add` links to DTEK's site, where the user looks the queue up, and shows the 12 queues (`queues_of` in `providers.py`). No settlement, street or house is asked. The subscription has an empty street, and the queue stands in the building's place («черга 2.1»), so a second queue is a second address and the same one is refused.
- **Schedules** from the mirror (`adapters/krem_mirror`), one file for all groups. DTEK's hour values become half-hour codes; the possible ones (`maybe`, `mfirst`, `msecond`) become «можливе» 🟡. They are in DTEK's legend but were not seen in a daily schedule, so `has_switching` stays false: no `remind_exact` setting, and a reminder would come before the possible outage.
- **A frozen mirror is a down source**: since 2026-12-21 18:03 UTC the mirror commits the file only when its content changes, so an old `lastUpdated` alone means nothing. When it is over an hour old, the client asks GitHub's API for the last hour's runs of the mirror's `scheduled.yml` and their jobs, newest first: the `kyiv-region` job must have parsed the schedule and no shared job may have failed. Another region's failure does not count (5 of 20 runs that evening failed, on Rivne where checked). A good run is remembered for its hour; none raises `SourceUnavailable`, and so does yesterday's file over an hour old whatever the runs say: the first run after midnight changes its `fact.today` (00:03 and 00:04 on 20 and 21 December), so `SCHEDULE_STALE` reaches the admin. The file itself would pass for an unchanged schedule. A group missing from a published day is an `ApiSchemaError`, but an unreadable tomorrow does not hide today. A copy older than the one already read (GitHub's caches) is ignored.
- **A backup schedule**: since 2026-12-30 the mirror fills the file from a second source when DTEK's site does not answer (its `plugins/regions/shared/backup.js`). `fact.update` is then `null`, so the schedule is dated by `lastUpdated`, and `meta.emergency` tells of emergency shutdowns: `true` makes every day of the file a `SUSPENDED_DAY`, as with YASNO. That lasts for an hour after the last file with `true`: the flag also disappears when the mirror switches between its two sources or cannot read the news (`false` with `bulletin: unknown`), and each time would push «Графік знову діє». Without shutdowns before it, `null` (not sure, or a part of the oblast) keeps the schedule.

Known limits:

- The mirror is someone else's: on 3 December its runs stopped at GitHub's repository size limit, and later its address changed. While it is down, the oblast gets no new schedules.
- A changed queue is not noticed: `SubqueueChecker` has nobody to ask. The confirmation says so.
- The job and step names are the mirror's: renamed, they look like a down source. A run where the mirror reads the oblast but refuses to publish it (`plan-render.js` only warns) passes for a good one until midnight.
- Anonymous GitHub API calls are limited to 60 an hour per IP: about 2 an hour are used normally. While the mirror fails, each poll costs one call and each new run one more; a run is asked about once.
- Emergency shutdowns have a flag only in a backup schedule (above). In a schedule read from DTEK they are free text (`attention`, e.g. «В частині Бучанського району застосовуються екстрені відключення»), which the bot does not show. So if the mirror reads DTEK's site for over an hour during the shutdowns, or the bot restarts while the flag is gone, the bot says that the schedule applies again. After the real end it says so up to an hour late.
- The flag is the mirror's reading of the headlines of news posts from the last 24 hours, not DTEK's own status, so the admin gets `SCHEDULE_SUSPENDED` once a day to check it.
