"""GH #84: ready-made Statuspage feeds an admin can add from the Providers page.

Each address was checked on 2026-12-28 (Stripe and Zoom on 2026-12-29): it
answers its summary and incidents feeds. Nothing is watched until an admin adds it; adding goes through the same
check as a typed address (custom_feeds.probe)."""
from typing import NamedTuple


class Entry(NamedTuple):
    name: str
    url: str
    tags: tuple


DEVELOPER = "Developer"
CLOUD = "Cloud"
DATA = "Data"
TEAM = "Team tools"
SECURITY = "Security"
TAGS = (DEVELOPER, CLOUD, DATA, TEAM, SECURITY)

ENTRIES = (
    Entry("CircleCI", "https://circleci.statuspage.io", (DEVELOPER,)),
    Entry("Bitbucket", "https://bitbucket.status.atlassian.com", (DEVELOPER, TEAM)),
    Entry("npm", "https://status.npmjs.org", (DEVELOPER,)),
    Entry("Python", "https://status.python.org", (DEVELOPER,)),
    Entry("Docker", "https://www.dockerstatus.com", (DEVELOPER, CLOUD)),
    Entry("JFrog", "https://status.jfrog.io", (DEVELOPER,)),
    Entry("HashiCorp", "https://status.hashicorp.com", (DEVELOPER, CLOUD)),
    Entry("Snyk", "https://status.snyk.io", (DEVELOPER, SECURITY)),
    Entry("Grafana Cloud", "https://status.grafana.com", (CLOUD, DATA)),
    Entry("New Relic", "https://status.newrelic.com", (CLOUD, DATA)),
    Entry("Sentry", "https://status.sentry.io", (DEVELOPER, DATA)),
    Entry("LaunchDarkly", "https://status.launchdarkly.com", (DEVELOPER,)),
    Entry("MongoDB Cloud", "https://status.mongodb.com", (CLOUD, DATA)),
    Entry("Snowflake", "https://status.snowflake.com", (DATA, CLOUD)),
    Entry("Supabase", "https://status.supabase.com", (DATA, CLOUD)),
    Entry("Elastic Cloud", "https://status.elastic.co", (DATA, CLOUD)),
    Entry("Jira", "https://jira-software.status.atlassian.com", (TEAM,)),
    Entry("Linear", "https://linearstatus.com", (TEAM,)),
    Entry("Notion", "https://www.notion-status.com", (TEAM,)),
    Entry("Figma", "https://status.figma.com", (TEAM,)),
    Entry("1Password", "https://status.1password.com", (SECURITY,)),
    Entry("Twilio", "https://status.twilio.com", (CLOUD,)),
    Entry("OpenAI", "https://status.openai.com", (CLOUD,)),
    Entry("Claude", "https://status.claude.com", (CLOUD,)),
    Entry("Stripe", "https://www.stripestatus.com", (DEVELOPER,)),
    Entry("Zoom", "https://www.zoomstatus.com", (TEAM,)),
)


def marked(added_urls) -> list:
    """The catalogue as rows for the page: each entry, and whether it is already
    on the list (added entries stay listed, marked as Added)."""
    taken = {u.rstrip("/").lower() for u in added_urls}
    return [{"name": e.name, "url": e.url, "host": e.url.split("//", 1)[1],
             "tags": list(e.tags), "added": e.url.rstrip("/").lower() in taken}
            for e in ENTRIES]
