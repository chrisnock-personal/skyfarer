# Agent skills

Two [Agent Skills](https://agentskills.io) (`SKILL.md` folders) that teach an
AI agent such as Claude Code, Cursor or Copilot to work with cloud provider
status:

| Skill | What it does | Needs |
|---|---|---|
| [`cloud-status-check`](cloud-status-check/SKILL.md) | One-off check of the public status feeds of AWS, Azure, Google Cloud, OVHcloud, DigitalOcean, Linode, Cloudflare, Scaleway and Hetzner for the regions you name | Python 3.9+, nothing else |
| [`skyfarer`](skyfarer/SKILL.md) | Query a running Skyfarer through its MCP server or CLI: open incidents, updates and tickets, SLA history, delivery and poll health | A Skyfarer instance and an API token |

## Install

Copy a skill's folder into your agent's skills directory. For Claude Code:

```sh
cp -r skills/cloud-status-check ~/.claude/skills/       # for all your projects
cp -r skills/skyfarer .claude/skills/                   # for one project
```

Other agents that read `SKILL.md` have their own skills folder; see their
docs.

## Try the checker without an agent

```sh
python3 skills/cloud-status-check/scripts/check_status.py --provider aws --region eu-west-2
```

It makes read-only requests to public status pages and needs no keys. Its
tests are in `tests/test_skill_check_status.py`.
