---
name: skyfarer
description: Query a running Skyfarer instance (self-hosted cloud provider status monitor) through its MCP server or CLI. Use to answer "is our cloud provider having an incident?", to look up an incident's updates, tickets and alerts, to report provider availability and SLA over a period, or to check that Skyfarer itself is polling and delivering notifications. Admin changes (providers, regions, rules, channels, tokens) only when the user asks for them.
license: MIT
compatibility: A running Skyfarer instance, its skyfarer-mcp server or skyfarer CLI, and an API token.
---

# Skyfarer

[Skyfarer](https://github.com/chrisnock-personal/skyfarer) polls the public
status pages of AWS, Azure, Google Cloud, OVHcloud, DigitalOcean, Hetzner,
Linode, Cloudflare, Scaleway, GitHub, Atlassian, Discord, Render and Netlify for the regions a team runs in. It raises and
updates tickets, sends alerts, and keeps incident and SLA history in
Postgres. This skill helps an agent use what Skyfarer has already collected,
instead of reading the raw feeds again.

If no Skyfarer is set up, use the `cloud-status-check` skill for a one-off
check, or point the user at the repo's Quick start.

## Connecting

Prefer the MCP server, `skyfarer-mcp`, over stdio. It needs the instance URL
and an API token:

```json
{
  "mcpServers": {
    "skyfarer": {
      "command": "skyfarer-mcp",
      "env": {
        "SKYFARER_URL": "https://127.0.0.1:8443",
        "SSL_CERT_FILE": "/full/path/to/cert.pem",
        "SKYFARER_TOKEN": "<token from Settings > API tokens>"
      }
    }
  }
}
```

- Install with `pipx install .` in the Skyfarer repo, or use the container
  image, which includes it.
- Tokens are made by an admin under **Settings > API tokens**. For an agent,
  use a *service account* with read scopes only: `status:read`,
  `incidents:read` and `history:read` cover the core tools; add
  `deliveries:read` for `skyfarer_deliveries` and `poll-log:read` for
  `skyfarer_poll_log`. A tool whose scope is missing returns 403.
- Never ask the user to paste a token into chat. Have them put it in the MCP
  client config or `~/.config/skyfarer/config.toml`
  (`[profiles.NAME]` with `url` and `token`).
- Without MCP, the `skyfarer` CLI does the same, with the same URL, token and
  profile settings. Put `--json` before the subcommand
  (`skyfarer --json status`); after it, the CLI rejects the flag.

## Read-only tools (always available)

| Question | MCP tool | CLI |
|---|---|---|
| Is anything happening right now? Are alerts being delivered? | `skyfarer_status` | `skyfarer --json status` |
| Which incidents match? | `skyfarer_incidents` (`state`, `provider`, `region`, `q`, `range`) | `skyfarer --json incidents list --state open` |
| What has the provider said, and which tickets and alerts went out? | `skyfarer_incident` (`id`) | `skyfarer --json incidents show ID` |
| How available was a provider over a period? | `skyfarer_history` (`range`: `30d`, `quarter`, `year`, `custom` + `from`/`to`; `provider`, `region`; `format: csv`) | `skyfarer --json history --range quarter` (`--csv PATH` for a file) |
| Did notifications go out? | `skyfarer_deliveries` (`channel`, `status`) | `skyfarer --json deliveries` |
| Is Skyfarer still reading the feeds? | `skyfarer_poll_log` | `skyfarer --json poll-log` |

Lists are newest first, 50 rows by default (200 max), and return
`next_cursor` for the next page. Provider names are as Skyfarer shows them
(`AWS`, `Azure`, `GCP`, `OVH`, `DigitalOcean`, `Linode`, `Cloudflare`,
`Scaleway`, `GitHub`, `Atlassian`, `Discord`, `Render`, `Netlify`,
`Hetzner`); region codes as configured (`eu-west-2`, `UK South`,
`GRA`, `FSN1`).

For a scripted gate, `skyfarer incidents list --fail-on-open` exits `7` while
any incident is open.

## Common tasks

**"Is it the cloud?" while debugging an outage**
1. `skyfarer_status` for open incidents and channel health.
2. If one matches the user's provider and region, `skyfarer_incident` for its
   updates and tickets.
3. Compare its start time with when the user's problem began. Report the
   incident title, the provider's latest update, its status page link and any
   ticket numbers.
4. If nothing is open, check `skyfarer_poll_log` before saying so: a recent
   successful poll makes "nothing reported" trustworthy; a failing or stale
   one doesn't.

**Post-incident or monthly report**
- `skyfarer_history` with the period, and optionally a provider or region,
  gives availability, downtime, error budget used and the longest incident.
  Planned maintenance is excluded, and overlapping incidents at one provider
  count once.
- Use `format: "csv"` when the user wants a spreadsheet.

**"Did we get alerted?"**
- `skyfarer_incident` lists the deliveries for that incident, and
  `skyfarer_deliveries` filtered by `status` shows failures across channels.
  Report failures with their channel and error.

## Admin tools (only with `--allow-writes`)

Started as `skyfarer-mcp --allow-writes`, the server adds:
`skyfarer_set_provider`, `skyfarer_set_rules`, `skyfarer_set_settings`,
`skyfarer_add_webhook`, `skyfarer_test_channel`, `skyfarer_add_user` and
`skyfarer_create_token`.

- Use them only when the user explicitly asks for that change. Say what will
  change before making it.
- `skyfarer_test_channel` sends a real test notification to a real ticket
  queue or pager. Confirm the channel first.
- `skyfarer_create_token`: always pass explicit scopes, the narrowest that
  do the job. It returns the new token once, in plain text. Tell the user to
  put it straight into the MCP client config or `config.toml`, and don't
  repeat it anywhere else.
- Secrets are write-only: settings and webhooks report whether a secret is
  set, never its value. Don't try to read one back.
- The token's own scopes and its user's role still apply, so a viewer token
  can't make changes even with this flag.

## Errors

- Tool results with `isError: true` carry the API's message. Read it and
  adjust instead of retrying blindly.
- `401`: token missing, wrong or revoked. `403`: the token lacks a scope or its
  user isn't an admin. Ask the user to fix the token; don't work around it.
- `429`: rate limited (120 requests a minute per token by default). Wait for
  the `Retry-After` time.
- The server exits with code 3 at start-up if no token is configured.

More detail: [docs/mcp.md](https://github.com/chrisnock-personal/skyfarer/blob/main/docs/mcp.md)
and the README's *API and CLI* section.
