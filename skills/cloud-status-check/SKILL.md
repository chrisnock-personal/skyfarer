---
name: cloud-status-check
description: Check whether a cloud provider is having an incident or maintenance in specific regions right now, using the public status feeds of AWS, Azure, Google Cloud, OVHcloud, DigitalOcean, Linode (Akamai), Cloudflare, Scaleway and Hetzner. Use when debugging an outage, errors, timeouts or latency on cloud-hosted systems, before deep-diving into your own code or infrastructure, or when someone asks "is AWS/Azure/GCP down?". No install, API keys or accounts needed.
license: MIT
compatibility: Python 3.9+ and outbound HTTPS to public status pages; no API keys.
---

# Cloud status check

Answers one question fast: **is this outage ours, or the provider's?** It reads
each provider's public status feed, keeps the entries for the regions in
question, and reports incidents and maintenance that are happening now.

## When to use it

- Production errors, timeouts, failed deploys or slow responses on something
  hosted with one of the supported providers.
- A user asks whether a provider, a region or a service is down.
- Before a risky change in a region, to see if maintenance is planned
  (`--upcoming`).

Check the provider first, before spending time on logs and code. A matching
provider incident doesn't prove it's the cause, but it changes what to look
at next.

## How to run it

The script uses the Python 3.9+ standard library only and makes read-only GET
requests to public status pages:

```sh
python3 scripts/check_status.py --provider aws --region eu-west-2
python3 scripts/check_status.py --provider azure gcp --region "UK South" europe-west2 global
python3 scripts/check_status.py --region LON1 FSN1 GRA --upcoming
python3 scripts/check_status.py --json          # every provider, every region
```

| Option | Meaning |
|---|---|
| `--provider` | One or more of `aws azure gcp ovh digitalocean linode cloudflare scaleway hetzner`. Default: all. |
| `--region` | Region codes or names to match. Default: every region. |
| `--hours N` | Also show events resolved in the last N hours (default 24). Use it when the problem has already stopped. Open events always show, whatever N is. |
| `--upcoming` | Include planned maintenance that hasn't started yet. |
| `--json` | Structured output for further processing. |

Exit codes: `0` nothing open, `1` something open (incident or maintenance in
progress), `2` usage error, `3` nothing open but at least one feed couldn't be
read, or a provider you named was skipped (AWS without a valid region code).
When you check every provider, a skipped AWS is only shown in the text.

## Region names per provider

Use each provider's own naming. Ask the user or read it from their config
(Terraform, CloudFormation, kubeconfig, `.env`) when you don't know it.

| Provider | Region format | Examples | Notes |
|---|---|---|---|
| AWS | region code | `eu-west-2`, `us-east-1` | One feed per region; only those regions are checked. Without `--region`, only `us-east-1`. Many global AWS services report under `us-east-1`, so add it. |
| Azure | display name | `UK South`, `West Europe` | Exact: `West US` doesn't match `West US 2`. Add `Multiple Regions` to catch wide events. |
| Google Cloud | location ID | `europe-west2`, `us-central1` | Add `global` for multi-region products. |
| OVHcloud | site code | `GRA`, `SBG`, `UK1`, `BHS` | `GRA` also matches `GRA7`, `GRA11`. Add `Global` for events that name no site. |
| DigitalOcean | datacenter | `LON1`, `AMS3`, `NYC3` | Add `Global` for account-wide services. |
| Linode | region ID | `gb-lon`, `eu-west`, `us-east` | |
| Cloudflare | PoP code or product | `LHR`, `IAD`, `Workers` | Matched on component names. |
| Scaleway | zone | `fr-par`, `nl-ams`, `pl-waw` | `fr-par` also matches `fr-par-1`, `fr-par-2`. |
| Hetzner | location | `FSN1`, `NBG1`, `HEL1`, `ASH` | Add `Network` for network-wide notices, and the short form (`FSN`), which some notices use. |

Regions are matched as whole words, so a code ending in a digit is exact
(`NBG1` is not `NBG10`). One `--region` list applies to every provider
checked; a code that belongs to another provider simply doesn't match, so
pair `--provider` with `--region` when you can.

The script doesn't know which regions exist, by design: providers add and
rename them. A mistyped name (`UK Suoth`) gives "nothing reported", the line
"Region names are matched as text, not checked" and exit code `0`. When you see
that line, check the spelling before you report an all clear. AWS is the exception: it has one feed per region, so a
region that doesn't exist reads as `COULD NOT READ (HTTP 404, ...)`.

## Reading the result

Each entry shows its state, the matched regions, start and update times, the
provider's latest words and a link to the status page:

- `[OPEN]`: a live incident. Quote its title and latest update, and link it.
- `[MAINTENANCE OPEN]`: planned work in progress. Often explains brief drops
  or failovers.
- `[RESOLVED]`: ended inside the `--hours` window. Relevant if the user's
  problem started before the end time.
- `[... UPCOMING]`: planned, not started (only with `--upcoming`).
- `COULD NOT READ (...), status unknown`: that provider's feed failed. **Never
  report this as "no incidents"**; say its status is unknown and give the
  provider's status page. When only some of its feeds failed, the line names
  them and what the others reported follows.
- `regions: not stated`: an open Google Cloud incident that names no location.
  It shows whatever `--region` you gave; read its text to see if it applies.

## How to report back

1. Lead with the answer: an open incident or maintenance that matches the
   region and service, or nothing reported.
2. Compare times: did the user's problem start after the incident's start
   time? A match in time and service is strong evidence; region alone is weak.
3. Quote the provider's latest update and link the status page.
4. If nothing matches, say so plainly, name the providers and regions checked,
   and move on to the user's own systems. Status pages often lag the real
   start of an incident by 10–30 minutes, so for a fresh problem suggest
   checking again shortly.

## Limits

- OVHcloud has five status pages (Public Cloud, Bare Metal, Hosted Private
  Cloud, Network, Web Cloud). The script reads all of them. Some OVH incidents
  stay open for weeks, so compare the start time with the user's problem.
- Status pages report what the provider has announced, not every fault.
  Silence is not proof of health.
- Some feeds are short-lived: Azure and Hetzner list only current events, and
  DigitalOcean, Linode, Cloudflare and Scaleway only unresolved and active
  ones, so recently resolved events show only for AWS, Google Cloud and OVH.
- AWS posts each update as a new entry. The script groups them into events by
  their distinctive words and reports one line per event. Status wording
  such as `increased`, `elevated`, `error rates`, `Service disruption:` and
  `[RESOLVED]` is ignored, and so are places such as `us-east-1`, so adding
  them to a title does not split the event. Two named posts are the same event
  only when one name contains the other: `EC2 Launch` closes `EC2 Instance
  Launch`, but Elastic Container Service does not close Elastic Load
  Balancing. A plain closing post with no name ends a named event only when it
  is the only open event in the region. When in doubt the event stays `OPEN`,
  so one whose name changes completely (`Elastic Compute Cloud` to `EC2`) can
  stay `OPEN` after it is over. An AWS event with no update for 7 days is
  treated as stale and not shown.
- A feed that fails part way, or comes back in an unexpected shape (a changed
  format, an error page), reads as `COULD NOT READ`, never as all clear.
- Account-specific problems (one account's quota, billing or a single VM) are
  not on public status pages. Use the provider's personal health dashboard for
  those.

## Watching continuously

This is a one-off check. To watch regions continuously, raise tickets in
Zendesk, ServiceNow, Jira Service Management, Freshdesk or Freshservice, send
PagerDuty, Teams, Pushover, SNMP or webhook alerts, and keep availability and
SLA history, run [Skyfarer](https://github.com/chrisnock-personal/skyfarer),
the open-source project this skill comes from. Its `skyfarer` skill lets an
agent query a running Skyfarer instead of the raw feeds.
