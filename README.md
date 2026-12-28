<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/skyfarer-logo-dark.svg">
    <img src="static/skyfarer-logo-light.svg" alt="Skyfarer" width="300">
  </picture>
</p>

[![Tests](https://github.com/chrisnock-personal/skyfarer/actions/workflows/tests.yml/badge.svg)](https://github.com/chrisnock-personal/skyfarer/actions/workflows/tests.yml)

**Skyfarer** keeps watch over the clouds you run on. It polls the public status
pages of AWS, Azure, Google Cloud, OVHcloud, DigitalOcean, Hetzner, Linode,
Cloudflare, Scaleway, GitHub, Atlassian, Discord, Render and Netlify for
incidents and maintenance in the regions or components you care about. It raises Zendesk, ServiceNow, Jira Service Management, Freshdesk or
Freshservice tickets and sends Pushover, PagerDuty, Microsoft Teams, email, SNMP trap and webhook
notifications, keeps the tickets up to date as the provider posts, then
follows up when the provider marks the incident clear. With an optional
read-only key on DigitalOcean, Hetzner or Linode, it also discovers which
regions hold your resources and says how many an incident touches. It never
monitors the health of individual VMs or services.

Providers, regions, channels and their keys are set in the dashboard, by
admins; viewers see the dashboard only. Everything is held in **Postgres**,
and the whole stack runs in Docker Compose.

For an illustrated tour of every feature, see the
[project overview](https://github.com/chrisnock-personal/project-overviews/blob/main/skyfarer/README.md).

![The Skyfarer dashboard: summary tiles, a card per provider, delivery channel health and recent poll cycles](docs/images/hero.png)


## Quick start

```bash
cp .env.example .env         # set SKYFARER_SECRET_KEY; regions and channels optional
docker compose up -d          # builds the image, starts Postgres, the poller and the dashboard
docker compose logs dashboard # shows the one-time setup code
```

Then open `https://127.0.0.1:8443`, enter the setup code and create the first
admin account. The dashboard makes a self-signed certificate on first start, so
the browser warns once; upload a trusted one later under **Settings > TLS
certificate**. Whatever regions and channels `.env` had are imported on that
first start; from then on they're changed in the dashboard, under Settings.

To tear it down (data is preserved in the `pgdata` volume):

```bash
docker compose down
```

## Architecture

```
┌───────────────────────────────────────────────────────────┐
│  docker compose                                            │
│                                                             │
│                        ┌──────────────────────────┐        │
│                   ┌───►│  poller                   │        │
│  ┌────────────┐   │    │  poll status feeds         │        │
│  │  postgres   │◄──┤    │  ↕ send notifications      │        │
│  │  :5432      │   │    │  ↕ write to postgres       │        │
│  │             │   │    └──────────────────────────┘        │
│  │  incidents  │   │    ┌──────────────────────────┐        │
│  │  poll_log   │   └───►│  dashboard                 │        │
│  └────────────┘        │  web UI and settings         │        │
│                         └──────────────────────────┘        │
└───────────────────────────────────────────────────────────┘
         ▲                              ▲
         │ 127.0.0.1:5432               │ 127.0.0.1:8443
         │ psql / pgAdmin                │ browser (HTTPS)
```

## Dashboard

The dashboard is at `https://127.0.0.1:8443` once the stack is up, for everyone
with an account. It opens in dark mode; the button at the top right switches to
light, and the browser remembers the choice. It shows:

- Summary tiles: open incidents and which providers they're on, maintenance
  under way and scheduled, new incidents in the last 24 hours, undelivered
  notices, and the last poll cycle
- A card per watched provider: its regions, and whether it's operational,
  has open incidents, is in maintenance, or had a feed that couldn't be read
  on the last poll. Where an account key is set, regions discovered from it
  and their resource counts are shown too
- Delivery health per notification channel, and a chart of the last 24 poll
  cycles with failures marked
- The `incidents` table: live incidents first, then maintenance under way,
  then upcoming work (soonest first). Filter by state (Active / Resolved /
  All) and provider, with the number of your account's resources in the
  affected regions where an account key is set; ticket numbers link to the
  ticket in Zendesk, ServiceNow, Jira, Freshdesk or Freshservice
- The last 50 notifications, with their status, attempts and any error
- The last 50 rows of `poll_log`, with errors called out
- Full-text search across incident title, summary, region, provider, and
  every stored update
- Time-range filtering (Today / 7d / 30d / 90d / All time, or a custom
  from–to date range), applied to the incidents, notifications and poll_log
  tables
- A **History & SLA** page (`/history`), linked in the header

The page auto-refreshes every 30 seconds. Admins also see **Settings**.

![Delivery channel health, and the poll cycle chart with failed feed reads marked](docs/images/health.png)

**HTTPS.** Gunicorn serves TLS 1.2 and up on port 8443; there is no plain HTTP
listener. On first start it makes a self-signed P-256 certificate covering
`localhost`, `127.0.0.1` and every name in `SKYFARER_TLS_NAMES` (a DNS name or
IP that browsers will use). **Settings > TLS certificate** shows its subject,
names, expiry and SHA-256 fingerprint, and accepts a PEM certificate with an
optional intermediate chain and its unencrypted private key, either as files or
pasted in. A bad pair is refused before anything changes. The files live in the
`skyfarer_certs` volume, separate from the database, with the key readable only
by the dashboard's user; back that volume up alongside `pgdata` to keep a
trusted certificate. The previous pair is saved as `.previous` and can be
restored. Installing one signals gunicorn to reload, so no restart is needed.
To terminate TLS in a proxy instead, set `SKYFARER_TLS=off` (plain HTTP on 8080,
so also change `DASHBOARD_EXPOSE`) and `DASHBOARD_HTTPS=true`.

## History and SLA

`History` in the header opens a report over 30 days, a quarter (90 days), a
year, or a custom from–to range, with optional provider and region filters and
a CSV export of every incident in the selection. It shows vendor availability,
total downtime, error budget used, the longest incident, a per-provider
breakdown and a monthly downtime chart.

Downtime is taken from each incident's own feed-reported start and end times,
clamped to the selected window; open incidents count up to now and are marked
*ongoing*. Overlapping incidents at one provider are counted once, so two
regions failing together don't read as twice the outage. Planned maintenance is
listed but excluded from downtime. Availability is the average across the
providers in view, and the error budget is the window's minutes multiplied by
`100 − target` for each of them; the strictest target in view applies to the
combined budget.

Admins set the target per provider under **Settings > SLA targets**. The
default is 99.90% and stored targets are recorded in the settings change
history like any other setting. Nothing here changes polling or alerting.

## API and CLI

Skyfarer has a JSON API at `/api/v1` for scripts, the CLI and agents.
`GET /api/v1/openapi.json` serves the machine-readable contract (no token
needed). Read endpoints are `status`, `incidents` (list and detail), `history`,
`deliveries` and `poll-log`; admin endpoints cover `settings`, `providers`,
`channels` (including test), `rules`, `webhooks`, `users`, `tokens` and
`bootstrap`. They call the same helpers as the HTML settings pages, so the two
views can't drift apart. Secrets are write-only: GET returns field names,
labels and configured flags, never values. Lists are cursor-paginated (50 by
default, 200 maximum), timestamps are ISO 8601, and errors are
`application/problem+json` with a `detail` and per-field `errors`.

Every endpoint other than `openapi.json` and `bootstrap` needs `Authorization:
Bearer <token>`; cookie sessions are not accepted. Admins create tokens under
**Settings > API tokens**, naming what they're for and choosing scopes such as
`incidents:read` or `settings:write`. A token is shown once and stored only as
a SHA-256 hash. It acts as its user, so a viewer's token can never write
anything even if given a write scope; admin endpoints check the role again on
every request.

For automation, create a *service account* (no password, no sign-in) to own the
token. Revoke a token from the same page; its `last_used_at` is recorded.

Requests are throttled per token and per client IP (120 and 300 per minute by
default), with `429` and `Retry-After` when exceeded. Counters are in Postgres,
so several dashboard workers share them. The two limits are startup settings,
not dashboard settings: set `SKYFARER_API_RATE_LIMIT` and
`SKYFARER_API_IP_RATE_LIMIT` in the environment before starting the dashboard
and restart it after changing them.

```sh
export SKYFARER_URL=https://127.0.0.1:8443
export SSL_CERT_FILE=./cert.pem        # copy of the self-signed cert.pem from the skyfarer_certs volume
export SKYFARER_TOKEN=sk_live_…        # or put both in ~/.config/skyfarer/config.toml
skyfarer status
skyfarer incidents list --state open --json
skyfarer history --range quarter --csv report.csv
skyfarer incidents list --fail-on-open  # exit 7 while anything is open
skyfarer providers set --name OVH --regions GRA SBG
skyfarer channels test zendesk
skyfarer webhooks add --name Ops --url https://example.com/hook
skyfarer users add --name Deploy --email deploy@example.test --kind service
skyfarer tokens create --name CI --user-id 4 --scopes incidents:read history:read
skyfarer settings set POLL_INTERVAL_SECONDS=60 --clear ZENDESK_API_TOKEN
```

The `skyfarer` command is installed in the container image, or with
`pipx install .` from the repo. It also has `providers|channels|webhooks|users|
tokens|settings|rules` subcommands and `deliveries`/`poll-log`. Use `--profile`,
`--url` and `--token` to override the config file
(`~/.config/skyfarer/config.toml`, with `[profiles.NAME]` sections). Tables are
printed by default; `--json` gives stable output for scripts. Exit codes are 0
(ok), 2 (usage/connection), 3 (auth), 4 (permission), 5 (not found), 6
(conflict), 7 (open incident found) and 8 (rate limited or a test failed).

Agents can use `skyfarer-mcp`, an MCP server over stdio built on the same
client. It exposes read-only status, incident, history, delivery and poll-log
tools by default; `--allow-writes` adds the admin tools. It reads the same
`SKYFARER_URL` / `SKYFARER_TOKEN` and profile as the CLI. See
[docs/mcp.md](docs/mcp.md) for client configuration and the tool list.

Two agent skills live in [skills/](skills/README.md): `skyfarer` teaches an
agent to use the MCP server and CLI, and `cloud-status-check` is a standalone
one-off check of the same public status feeds, for when no Skyfarer is
running. Copy either folder into your agent's skills directory.

For an unattended first install, set `SKYFARER_BOOTSTRAP_ADMIN_NAME`,
`SKYFARER_BOOTSTRAP_ADMIN_EMAIL` and either
`SKYFARER_BOOTSTRAP_ADMIN_PASSWORD` (the admin can sign in immediately) or
`SKYFARER_BOOTSTRAP_ADMIN_TOKEN` (a bearer token is minted and the admin gets a
setup link to choose a browser password). They only act when `users` is empty;
the browser `/setup` flow is unchanged. `skyfarer bootstrap` does the same
against a running, uninitialised instance using `SKYFARER_BOOTSTRAP_SECRET` as
`X-Bootstrap-Secret`. See the design on
[issue #7](https://github.com/chrisnock-personal/skyfarer/issues/7).

## Settings and accounts

Most settings are kept in the database and changed in the dashboard. A handful
stay in `.env`: `SKYFARER_SECRET_KEY`, the Postgres connection, the dashboard's
address, `SKYFARER_TLS` and `SKYFARER_TLS_NAMES`, the feed URLs (which only
change for testing) and the API rate limits (which need a dashboard restart to
apply). Everything else is managed here:

- **Providers and regions.** Each provider can be switched on or off without
  losing its regions. Regions are added as tags, with suggestions of common
  codes, and there's the keyword filter, the poll interval and how long a quiet
  AWS incident stays open. DigitalOcean,
  Hetzner and Linode also take an optional read-only account key: it watches
  the regions with your resources and counts them in incidents, without
  configuring those regions by hand. Secrets are replaced or removed the same
  way as channel keys.
- **Channels.** The alert rules (which events, how old is too old, how long to
  retry, maintenance), then Zendesk, ServiceNow, Jira Service Management,
  Freshdesk, Freshservice, Pushover, PagerDuty, Teams, email and SNMP, each with its
  own switch, editor and test button. A test uses the saved settings: a
  ServiceNow, Jira, Freshdesk or Freshservice test creates a ticket and resolves
  it, a Zendesk test opens a ticket and sets it to pending.
- **Webhooks.** Any number, each with its own URL, method, events, template,
  headers and signing secret.
- **SLA targets.** Per-provider availability percentages for History & SLA,
  defaulting to 99.90%.
- **API tokens.** Named bearer tokens with per-resource scopes, plus service
  accounts to own them. Shown once, stored only as a hash.
- **Single sign-on.** Optional OIDC authorization code with PKCE. Map an
  identity provider's role claim, emails or groups to admin/viewer; new people
  can be created on first sign-in. Local passwords stay as a fallback. See
  [docs/oidc.md](docs/oidc.md).
- **TLS certificate.** The current HTTPS certificate, its names, expiry and
  fingerprint; upload a trusted PEM pair, restore the previous one or make a
  fresh self-signed pair. Described under [Dashboard](#dashboard).
- **Users and access.** Admins see and change everything; viewers see the
  dashboard and nothing under Settings. There's always at least one admin, and
  nobody can change their own role.

![Settings > Providers and regions: a card per provider with its feed status, region tags, suggestions and a switch](docs/images/settings-providers.png)

![Settings > Channels: alert rules, the ticket and alert channels with their status, and two webhooks](docs/images/settings-channels.png)

**How changes take effect.** The poller reloads the settings at the start of
every poll, so a change applies within one poll interval, without a restart.
Settings are checked when they're saved: a template with an unknown field,
extra fields that aren't JSON, or a channel left half set up is refused with a
message, and nothing is saved.

**Secrets.** Keys, passwords (the SMTP one too), tokens, Teams' workflow URL and webhook headers
are encrypted in the database with a key derived from `SKYFARER_SECRET_KEY`.
Once saved they can't be read back through the dashboard: it shows when and by
whom each was set, and offers to replace or remove it. Keep the secret key with
your backups: without it, the stored secrets can't be decrypted and have to be
entered again.

![The ServiceNow editor: a stored password with a Replace button, and the result of a test ticket](docs/images/servicenow-editor.png)

**Accounts.** On the first visit with no accounts, the dashboard asks for a
setup code that it prints to its own log, so whoever reaches the page first
can't take the admin account. Further people are added by an admin, who gets a
one-time setup link to pass on (Skyfarer sends no email); it expires after 24
hours. The same is how a forgotten password is reset. Passwords are hashed
(scrypt); after five wrong attempts for one email from one address, that pair
waits 15 minutes. Email addresses used for that throttle are capped at 254
characters. The dashboard refuses request bodies over 1 MB with HTTP 413,
before parsing them; TLS certificate uploads remain capped at 256 KB each.

With OIDC enabled, the login page also offers the provider's sign-in. The first
admin still comes from the setup code; provider claims only map to roles after
the signed ID token has been checked. Details and provider setup are in
[docs/oidc.md](docs/oidc.md).
Sessions last 12 hours. With the built-in HTTPS the session cookie is only
sent over HTTPS automatically. If a proxy terminates TLS instead
(`SKYFARER_TLS=off`), set `DASHBOARD_HTTPS=true`: the cookie is then secure and
the dashboard takes the client's address, scheme and host from the proxy's
`X-Forwarded-*` headers (for setup links and the sign-in throttle). Leave it
unset without a proxy, so those headers aren't trusted. The setup code and the failed-attempt counts live
in Postgres, so the dashboard can run under gunicorn with several workers or
replicas.

![Users and access: the two roles, the people, and the change history](docs/images/users.png)

A viewer sees the dashboard without the Settings link:

![The dashboard header for a viewer: no Settings link](docs/images/viewer.png)

**Change history.** Every change is recorded with who made it and when,
including switches, regions added and removed, and users added or removed.
Secret changes are recorded as "replaced" or "removed", never with the value.

### Adding another status feed

Settings > Providers and regions > **Add a provider** takes the address of any
Statuspage-style status page (`https://status.example.net`). The feed is
checked before it is added: https only, including redirects, and at most 5 MB.
An added feed keeps everything until you untick components, can be renamed,
and can be removed (its open incidents are then closed without notices).
The API, CLI and SLA target settings list the built-in providers only; added
feeds use the default SLA target.

## Database schema

### `status_feeds`

Status feeds added by address: name, page address, on or off, the component
names the feed lists and the ones chosen (`["*"]` for all).

### `incidents`

| Column | Type | Notes |
|--------|------|-------|
| id | serial | PK |
| guid | text | unique -the RSS entry ID (for AWS, the entry that opened the incident) |
| provider | text | AWS, Azure, GCP, OVH, DigitalOcean, Linode, Cloudflare, Scaleway, GitHub, Atlassian, Discord, Render, Netlify or Hetzner |
| region | text | matched region(s) |
| title | text | feed entry title (for AWS and Azure, the newest update's) |
| summary | text | cleaned description (for AWS and Azure, the newest update's) |
| update_count | integer | later AWS or Azure entries attached to this incident |
| is_maintenance | boolean | planned work rather than a fault |
| resource_counts | jsonb | `{region: count}` from the latest account API read; NULL when there is no usable key |
| resources_affected | integer | total of `resource_counts` for the incident's regions; NULL when there is no usable key |
| link | text | URL to status page |
| feed_published | text | published timestamp from RSS |
| feed_updated | text | updated timestamp from RSS |
| state | text | `open` or `resolved` |
| ticket_id | integer | Zendesk ticket number |
| detected_at | timestamptz | when the incident actually started, per the feed's own `published` time (falls back to poll time if the feed entry has no parseable date) |
| resolved_at | timestamptz | when the incident actually resolved, per the feed's own `updated` time (same fallback) |
| ingested_at | timestamptz | when *our poller* first wrote this row -independent of the feed's own timeline, useful for spotting poller lag |
| created_at | timestamptz | row creation time |
| updated_at | timestamptz | last row modification |

Note: an incident that's already resolved the first time the poller sees it
(common for OVH maintenance notices) will have `detected_at` and `resolved_at`
set from the feed's published/updated timestamps -which may be identical if
the feed itself only reports one timestamp for the whole notice. That's a
real zero-duration event, not a poller artifact; `ingested_at` will show when
the poller actually picked it up, which can lag well behind both.

### `incident_updates`

AWS posts each update on an event as a separate feed entry with its own GUID,
and Azure rewords its entries as an event goes on. Each update is stored here
against the incident, one row per update.

| Column | Type | Notes |
|--------|------|-------|
| incident_id | integer | FK to `incidents.id` |
| guid | text | unique -the update's own RSS entry ID |
| title, summary, link | text | the update as published |
| feed_published | text | published timestamp from RSS |
| published_at | timestamptz | the same, parsed |
| ingested_at | timestamptz | when the poller stored it |

### `tickets`

Records in ticketing systems other than Zendesk, whose ticket number is
`incidents.ticket_id`. One row per incident per system.

| Column | Type | Notes |
|--------|------|-------|
| incident_id | integer | FK to `incidents.id` |
| system | text | `servicenow`, `jsm`, `freshdesk` or `freshservice` |
| ref | text | the system's own ID (a ServiceNow `sys_id`, a Jira key, a Freshdesk or Freshservice ticket ID) |
| number | text | what people call it (`INC0010001`, `ITSM-12`, `#42`) |
| created_at | timestamptz | when it was created |

### `provider_resources`

The last good read from each optional account API, one row per provider and
region. The poller refreshes it each cycle; a failed read leaves the old rows
in place, and removing a key clears them.

| Column | Type | Notes |
|--------|------|-------|
| provider | text | `DigitalOcean`, `Hetzner` or `Linode` (part of the PK) |
| region | text | status-page region code (part of the PK) |
| count | integer | number of that provider's compute resources in the region |
| discovered_at | timestamptz | when the read succeeded |

### `notifications`

The delivery queue: one row per notice per channel. See
[Notifications](#notifications).

| Column | Type | Notes |
|--------|------|-------|
| incident_id | integer | FK to `incidents.id` |
| channel | text | `zendesk`, `servicenow`, `jsm`, `freshdesk`, `freshservice`, `pushover`, `pagerduty`, `teams`, `email` or `snmp`; each outbound webhook is `webhook-<id>` |
| event | text | `opened`, `updated` or `resolved` |
| payload | jsonb | the notice's content |
| status | text | `pending`, `sent` or `failed` |
| attempts | integer | delivery attempts so far |
| last_error | text | why the last attempt failed |
| created_at | timestamptz | when it was queued |
| next_attempt_at | timestamptz | earliest next try |
| sent_at | timestamptz | when it was delivered |

### `settings`, `webhooks`, `users`, `settings_log`

The dashboard's settings (keyed by their `.env` names, secrets encrypted, plus
`SLA_TARGET_*` for the History report), the webhooks, the accounts (password
hashes, and setup links as SHA-256 hashes) and the change history. See
[Settings and accounts](#settings-and-accounts).

### `api_tokens`

Named bearer tokens, one row per token. `token_hash` is the SHA-256 of the
plaintext shown once at creation; `scopes` is a text array, always capped by
the owning user's role. `last_used_at` and `revoked_at` make tokens auditable
and revocable. Service accounts are ordinary users with `kind = 'service'` and
no password. See [API and CLI](#api-and-cli).

### `poll_log`

One row per poll cycle -useful for spotting gaps or failures.

| Column | Type | Notes |
|--------|------|-------|
| polled_at | timestamptz | when the cycle ran |
| entries_seen | integer | total RSS entries parsed |
| tickets_created | integer | new incidents this cycle (the name predates the delivery queue) |
| tickets_resolved | integer | incidents resolved this cycle |
| open_count | integer | incidents still open |
| error | text | null on success |
| feed_errors | text | feeds that couldn't be read, as `Provider: reason; ...` |

## Incident lifecycle

```
Feed entry appears         → row inserted (state=open), notices queued,
                             Zendesk / ServiceNow / Jira / Freshdesk /
                             Freshservice ticket
Provider posts an update   → stored with the incident, row shows it,
                             "updated" notices queued: a ticket note (and an
                             alert, if NOTIFY_EVENTS includes updated)
Resolved status found      → row → resolved, notices queued,
                             Zendesk note + ticket → pending,
                             ServiceNow work note + record → Resolved,
                             Jira comment + Resolve transition,
                             Freshdesk, Freshservice note + status → Resolved
Operator reviews & closes  → manual step in Zendesk; ServiceNow auto-closes
```

If an entry is already resolved the first time the poller sees it, it's recorded in the database but nothing is sent.

### How resolution is detected

Only the provider's own status markers count, not words in the text, so an
update such as "power has not yet been restored" leaves the incident open.

- **OVH** (a Statuspage feed): the status word on the newest update.
  `Resolved`, `Completed` and `Postmortem` end an incident; `Investigating`,
  `Identified`, `Monitoring`, `Scheduled` and the like don't.
- **AWS**: `[RESOLVED]` or `Service is operating normally` in the title, or
  "the issue has been resolved" in the text (not "once the issue ..." or
  "... for some customers").
- **Azure**: a title starting `Mitigated` or `Resolved`, or the event leaving
  the feed. The feed only lists events in progress, so an open incident ends
  when nothing is listed for its regions any more. That check needs a good
  read of the feed: a failed fetch closes nothing.
- **Google Cloud**: the incident has an `end` time.
- **DigitalOcean, Linode, Cloudflare, Scaleway, GitHub, Atlassian, Discord, Render, Netlify** (Statuspage JSON API): the
  incident's status is `resolved` or `postmortem`, or a maintenance's is
  `completed`.
- **Hetzner**: the newest update is labelled `Resolved` or `Completed`, or the
  notice leaves the feed. Like Azure's, the feed only lists current and
  upcoming notices, and only a good read of it closes anything.

A feed that can't be read leaves its incidents as they were, and is shown on
the dashboard and recorded in `poll_log.feed_errors`.

### Updates on providers with a stable event ID

Most providers keep one ID for an incident's whole life and change what it
says: the Statuspage providers, OVH, Hetzner and Google Cloud. Each poll
compares an open incident's title and latest update with what was stored, and
a difference is an update, handled like an AWS or Azure one: stored in
`incident_updates`, shown on the incident's row, added to its ticket as a note,
and sent to alert channels if `NOTIFY_EVENTS` includes `updated`. An update is
identified by the incident's ID plus a hash of its words, so the same text is
never recorded twice. Several updates between two polls arrive as one, with the
newest text.

### Providers without a stable event ID

AWS publishes each update as a separate entry with its own GUID, no event ID,
and a title that changes as the event progresses. Updates are matched by region
and by the words in the title that name what is affected, so one service's
closing post doesn't end another's event. Everything from the first unresolved
entry to the entry that resolves it is one incident with one ticket. New updates go on the ticket as a single internal note per
poll cycle, and on the dashboard the row shows the newest update and how many
there have been. A closing post worded unlike the rest can miss its incident,
so an AWS incident with no update for 7 days is closed. Change the period under
Settings > Providers and regions, or with
`skyfarer settings set AWS_STALE_DAYS=14` (whole days, 1 to 3650).

Azure is handled the same way, because one event's title gets reworded several
times. Any change to an entry's title or text counts as an update, and entries
sharing a watched region with an open incident belong to it.

Azure's feed has been empty whenever this has been checked, so this handling
comes from Azure's published history and reports of its feed's behaviour, not
from a live entry. Check it against the first real Azure event you see: entries
that name no watched region are logged, as are entries with no parseable date.


## Notifications

Ten channels plus any number of webhooks, each set up under Settings >
Channels (or in `.env` before the first start). Any can run alone. Zendesk,
ServiceNow, Jira Service Management, Freshdesk and Freshservice are the
ticketing channels; the rest alert people and systems. The
settings column gives each setting's name in `.env` and in the database.

| Channel | What it sends | Settings |
|---------|---------------|----------|
| Zendesk | A ticket, internal notes for updates, pending when resolved | `ZENDESK_*`, `ZD_TICKET_*` |
| ServiceNow | A record in the `incident` table through the Table API, work notes for updates, Resolved (with a close code) when the incident ends | `SERVICENOW_*` |
| Jira Service Management | A request in a service desk through its REST API, internal comments for updates, resolved through a workflow transition when the incident ends | `JSM_*` |
| Freshdesk | A ticket from a requester email you choose, private notes for updates, status Resolved (or Closed) when the incident ends | `FRESHDESK_*` |
| Freshservice | A ticket from a requester email you choose, private notes for updates, status Resolved (or Closed) when the incident ends | `FRESHSERVICE_*` |
| Pushover | A push message per event, with a link to the status page | `PUSHOVER_TOKEN`, `PUSHOVER_USER`, `PUSHOVER_PRIORITY` |
| PagerDuty | An Events API v2 alert, resolved automatically when the incident ends | `PAGERDUTY_ROUTING_KEY`, `PAGERDUTY_SEVERITY` |
| Microsoft Teams | An Adaptive Card, posted to a Workflows webhook | `TEAMS_WEBHOOK_URL` |
| Email | One message per event to every recipient, over STARTTLS or TLS with the certificate checked. The sender is also the login name | `EMAIL_SMTP_HOST`, `EMAIL_SMTP_SECURITY`, `EMAIL_FROM`, `EMAIL_TO`, `EMAIL_SMTP_PASSWORD` |
| SNMP traps | A v2c trap to each receiver, defined in `SKYFARER-MIB.txt` | `SNMP_TRAP_TARGETS`, `SNMP_COMMUNITY`, `SNMP_BASE_OID` |
| Webhooks | A request to any URL, with a JSON document or a body of your own | One per webhook, under Settings; `WEBHOOK_*` in `.env` describes the first |

**What reaches the channels that interrupt people.** The ticketing channels
record every incident. The other channels skip incidents published more than
`NOTIFY_MAX_AGE_HOURS` ago (24) and scheduled maintenance
(`NOTIFY_MAINTENANCE`), so a first start doesn't page anyone for what's already
in the feeds or for next month's work. They get the events in `NOTIFY_EVENTS`,
by default `opened` and `resolved`. A channel only hears that an incident ended
if it heard it begin.

**How delivery works.** A poll cycle queues notices in the `notifications` table
in the same transaction that records the incident, and they're sent after it
commits. So a cycle that fails partway sends nothing and repeats nothing, each
channel fails and retries alone, and a ticketing outage doesn't delay a page.
Notices for one incident on one channel stay in order.

| Result | What happens |
|--------|--------------|
| Network error, HTTP 5xx | Retried with growing gaps, up to an hour apart, for `NOTIFY_RETRY_HOURS` (24) |
| HTTP 429 | The same, except Pushover, whose rules say not to retry a 4xx |
| HTTP 401, 403 from a ticketing channel | The same, so tickets survive an expired token or password |
| Other HTTP 4xx | Marked failed, not retried |
| Email: no connection, bad certificate, SMTP 4xx | Retried the same way. A lost reply can mean the same email arrives twice (same Message-ID) |
| Email: SMTP 5xx, such as a refused login | Marked failed, not retried. If only some recipients are refused, the rest get it and it is not sent again |

**ServiceNow.** Records are created through the Table API (`/api/now/table/incident`
by default, `SERVICENOW_TABLE` to change it) as an integration user with
`SERVICENOW_USER` and `SERVICENOW_PASSWORD`, or with an OAuth bearer token in
`SERVICENOW_TOKEN`. Each record gets `correlation_id` `skyfarer-<incident id>`
and `correlation_display` `Skyfarer`, so it can be found from the incident and
matched by dedup rules. Impact and urgency (1 to 3), the assignment group,
caller and category are settings, and `SERVICENOW_EXTRA_FIELDS` takes a JSON
object of any other fields, such as `{"contact_type": "monitoring"}`. When the
provider says it's over, the record moves to Resolved (state 6) with
`SERVICENOW_CLOSE_CODE` and close notes, and ServiceNow's own auto-close closes
it later; `SERVICENOW_RESOLVE=false` only adds a work note and leaves it for a
person. The close code must be one your instance accepts.

**Jira Service Management.** Requests are raised in the service project
`JSM_PROJECT` (its key, such as `ITSM`) with the request type
`JSM_REQUEST_TYPE` (its name; empty takes the project's first), as the
Atlassian account `JSM_EMAIL` with a personal API token from id.atlassian.com
(an organisation admin API key won't work). The account must be an agent on the
service desk.

Updates are internal comments. When the incident ends, Skyfarer adds an
internal comment and applies the workflow transition named in `JSM_TRANSITION`
(by default `Resolve`; part of a name will do), found through Jira's issue API,
because the Service Desk API only offers the transitions a customer may make.
`JSM_RESOLVE=false` leaves a comment instead. A name that doesn't exist fails
with a list of the ones that do, which the test button shows.

`JSM_EXTRA_FIELDS` adds request fields, such as `{"priority": {"name":
"High"}}`. Tested against a real Jira Service Management Cloud site with the IT
service management template, where `Resolve` moves a request to Completed.

![The Jira Service Management editor, with the site name and account email blurred](docs/images/jsm-editor.png)

**Freshdesk.** Tickets are created through the v2 API with an agent's API key
(`FRESHDESK_API_KEY`, from the agent's profile settings), from the requester
`FRESHDESK_REQUESTER_EMAIL`, such as `skyfarer@yourcompany.com`, which
Freshdesk adds as a contact. Priority, group, tags and any other fields
(`FRESHDESK_EXTRA_FIELDS`, such as `{"type": "Incident"}`) are settings.
Updates are private notes; when the incident ends, Skyfarer adds a private note
and sets the status to Resolved, or Closed with `FRESHDESK_RESOLVED_STATUS=5`.
If your helpdesk requires fields before a ticket can be resolved, Freshdesk's
refusal names them, and the test button shows it. So far only tested against a
stand-in for the API.

**Freshservice.** The same v2 API, at `*.freshservice.com`, with its own
settings: `FRESHSERVICE_DOMAIN`, an agent's `FRESHSERVICE_API_KEY` and the
requester `FRESHSERVICE_REQUESTER_EMAIL`. Priority, group, tags and other fields
(`FRESHSERVICE_EXTRA_FIELDS`, such as `{"custom_fields": {"cf_service": "Cloud"}}`)
are settings too. Updates are private notes; when the incident ends, Skyfarer
adds a private note and sets the status to Resolved, or Closed with
`FRESHSERVICE_RESOLVED_STATUS=5`. `FRESHSERVICE_RESOLVE=false` only adds the
note. Freshservice's refusals name the fields at fault, which the test button
shows. Like Freshdesk, so far tested against a stand-in rather than a real
account.

**Webhooks.** For anything else: a chat tool, an on-call service, an automation
platform or your own system, as many as you need. Each sends its own requests,
retries alone and has its own row in the dashboard's delivery health. By
default a webhook sends a JSON document:

```json
{"source": "skyfarer", "event": "opened", "incident_id": 42, "provider": "DigitalOcean",
 "region": "LON1", "title": "Droplet creates failing in LON1", "summary": "Investigating: ...",
 "link": "https://status.digitalocean.com/incidents/abc123", "published": "2026-11-08 15:03 UTC",
 "updated": "2026-11-08 15:03 UTC", "noticed": "2026-11-08 15:03 UTC", "update_count": 0,
 "resources_affected": 3, "resource_impact": {"total": 3, "regions": {"LON1": 3}}}
```

They are blank when there's no usable account key. A zero means the key was
read and none of that account's resources are in the affected regions. Tickets
and alerts leave out the count when there's no key; SNMP traps carry it as
`sfResourcesAffected` (`-1` when unknown).

`incident_id` is the same on an incident's `opened` and `resolved` notices, so
the receiver can pair them; the `X-Skyfarer-Event` and `X-Skyfarer-Incident`
headers carry both too. A body template replaces the document with your own,
filling in `{{field}}` placeholders; with a JSON content type, each value is
escaped for use inside a JSON string, so a Slack-style message is:

```
{"text": "{{event}}: [{{provider}}] {{region}} {{title}} {{link}}"}
```

A template is checked when it's saved: an unknown placeholder, or one that
wouldn't make valid JSON, is refused with a message. Extra headers (a JSON
object) can carry an API key, and a signing secret signs each request with
`X-Skyfarer-Signature: sha256=<HMAC-SHA256 of the body>`, so the receiver can
check it came from Skyfarer. Each webhook can pick its own events; with none
ticked, it follows the alert rules.

Failures show on the dashboard. Retries run once per poll cycle, so a retry
can't happen more often than `POLL_INTERVAL_SECONDS`. An SNMP trap is one UDP
packet with no acknowledgement: `sent` means it left this host, not that a
receiver got it. The MIB's OID sits under the experimental arc; if you have your
own enterprise number, change `SNMP_BASE_OID` and the MIB together.

## Useful queries

```sql
-- Current open incidents
SELECT provider, region, title, ticket_id, detected_at
  FROM incidents WHERE state = 'open' ORDER BY detected_at;

-- Average time-to-resolve by provider
SELECT provider,
       AVG(resolved_at - detected_at) AS avg_resolve_time
  FROM incidents
 WHERE state = 'resolved' AND resolved_at IS NOT NULL
 GROUP BY provider;

-- Last 20 poll cycles
SELECT * FROM poll_log ORDER BY polled_at DESC LIMIT 20;

-- Incidents in the last 7 days
SELECT * FROM incidents
 WHERE detected_at > NOW() - INTERVAL '7 days'
 ORDER BY detected_at DESC;
```

## Filtering what gets ingested

Two layers of filtering decide whether a feed entry is written to the
database at all:

1. **Region** (`*_REGIONS`) -AWS only polls the region
   feeds you list; OVH entries must mention one of your listed regions as a
   whole word. `GRA` matches `[GRA]`, `GRA11` and `gra7`, not "upgrade" or
   "migrated". A code ending in a digit is exact, and `SBG` is the safer
   setting for titles such as `[SBG5/7]`, where `SBG7` doesn't appear as such.
   Azure's `AZURE_REGIONS` takes display names, matched exactly: `West US`
   isn't `West US 2`, and `Central US` isn't `South Central US`. Include
   `Multiple Regions` to catch broad events, or use `*` for all of them.
   `GCP_REGIONS` takes location IDs from `incidents.json` (`europe-west2`,
   `global`), matched exactly.

   DigitalOcean, Linode, Cloudflare and Scaleway are read through their
   Statuspage JSON API, and regions are matched the same whole-word way
   against each incident's affected components and its title: `LON1` or
   `Global` on DigitalOcean, `GB-LON` or `Linode.com` on Linode, airport
   codes such as `LHR` on Cloudflare, `fr-par` (which also matches
   `fr-par-1`) on Scaleway. GitHub, Atlassian, Discord, Render and Netlify
   (`<NAME>_REGIONS`) are read the same way: component names, title words or `*`
   (Atlassian names no components). Hetzner's `HETZNER_REGIONS` takes locations
   (`FSN1`, `NBG1`, `HEL1`, `ASH`), matched against each notice's title,
   category and text; many Hetzner notices name no location, so add the
   categories `Network` or `General`, or `*`, to catch those.

   `*` watches everything a provider publishes. A provider with no regions, or
   switched off under Settings, isn't read at all —except that an optional
   account key on DigitalOcean, Hetzner or Linode adds the regions where your
   resources are. Only those providers' compute instances are counted (Droplets,
   servers and Linodes); no individual VM or service is checked. The key is
   read-only, and a failed API read leaves the last good region list in place.
2. **Keywords** (`FILTER_KEYWORDS`, optional) -a comma-separated list of
   words. If set, an entry must also contain at least one of these
   (case-insensitive, matched against title + summary) to be ingested.
   Leave it blank to ingest everything that already passes the region
   filter.

   ```
   FILTER_KEYWORDS=Compute,Storage
   ```

Entries that don't pass are skipped before any database write or
notification -they never appear in `incidents`, `poll_log`'s `entries_seen` count,
or the dashboard. Both are set under Settings > Providers and regions, and a
change applies from the next poll.

## Backups

Two things make a Skyfarer install: the Postgres database, which holds the
incidents, the settings, the webhooks and the accounts, and
`SKYFARER_SECRET_KEY` in `.env`, without which the keys, passwords and tokens
stored in the database can't be decrypted. Back up both, and keep them apart:
a copy of the database is no use to anyone without the key.

**Back up**, while everything runs:

```bash
docker compose exec -T db pg_dump -U skyfarer -Fc skyfarer > skyfarer-$(date +%F).dump
```

`-Fc` is Postgres's compressed custom format. Use your `POSTGRES_USER` and
`POSTGRES_DB` if you changed them. Run it from cron for a daily copy.

**Restore**, onto the same install or a new one with the same
`SKYFARER_SECRET_KEY` in its `.env`:

```bash
docker compose stop poller dashboard
docker compose exec -T db pg_restore -U skyfarer -d skyfarer --clean --if-exists < skyfarer-2026-11-09.dump
docker compose start poller dashboard
```

Everyone signs in as before; the settings, webhooks and change history are as
they were; and queued notices are sent on the next poll. Stopping the poller
and dashboard first keeps them from writing while the tables are replaced.

**If the key is lost**, restore the database anyway with a new key: incidents,
history, accounts and every other setting come back. Each secret that can't be
read is marked "Unreadable" under Settings > Channels and named in the
poller's log; the channel shows as incomplete until it's entered again. A
webhook whose signing secret or headers can't be read is held back rather than
sent unsigned or without its key.

## Running outside Docker

If you prefer to run the poller directly:

```bash
pip install -r requirements.txt
export POSTGRES_HOST=localhost   # or wherever your PG is
python poller.py --init-db
python poller.py --once --dry-run   # test first
python poller.py                     # continuous
export SKYFARER_CERT_DIR=./certs      # or keep the default /certs
python tls.py --ensure                # make the first self-signed certificate
python dashboard.py                  # the dashboard, HTTPS on :8443 (Flask's own server)
gunicorn --config gunicorn.conf.py    # as compose runs it (TLS on 8443)
```

`requirements.txt` pins both direct and transitive packages, so Docker, CI and
local installs resolve the same versions. Refresh those pins deliberately and
run the full suite on Python 3.12, the version in the image.

The dashboard can use several workers (set `DASHBOARD_WORKERS` in compose) or
replicas: the first-run setup code and the sign-in throttle are in Postgres.

## Modes

| Flag | Behaviour |
|------|-----------|
| *(none)* | Continuous loop, polling every `POLL_INTERVAL_SECONDS` |
| `--once` | Single poll then exit (ideal for cron) |
| `--dry-run` | Fetches feeds, logs matches, sends no notifications |
| `--init-db` | Creates tables/indexes then exits |

## Tests

```bash
python -m unittest discover tests
```

Covers each channel's payload against its published limits, which failures
retry, what gets queued for which channel, delivery order, and settings checks,
plus region matching and parsing for the Statuspage and Hetzner feeds (from
trimmed copies of real payloads), and how stored settings reach the poller,
switches, secret encryption, the change history's wording, updates on
providers with a stable incident ID, and the History report's numbers, CSV and
page rendering, plus API authentication, scopes, pagination, the OpenAPI
document, the token and TLS settings pages, certificate generation and the
gunicorn HTTPS config, and the CLI. They need no database or
network. CI runs them on Python 3.12 (the image's version) and 3.13, and builds
the Docker image, on every push and pull request.

## .env reference

See `.env.example` for the full list with comments. Most settings are read once,
on the first start, and imported into the database; after that, change them in
the dashboard. The exceptions stay in the environment: `SKYFARER_SECRET_KEY`,
the Postgres connection, the dashboard's address, `SKYFARER_TLS` and
`SKYFARER_TLS_NAMES`, the feed URLs (testing only) and the two
`SKYFARER_API_*_RATE_LIMIT` values. The rate limits and the TLS switch are read
when the dashboard starts, so restart it after editing them. The certificate
itself is changed under Settings > TLS certificate, not in `.env`.

## License

MIT. See [LICENSE](LICENSE).
