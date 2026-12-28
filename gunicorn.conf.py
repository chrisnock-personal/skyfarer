"""Gunicorn settings for the dashboard: HTTPS (TLS 1.2+) unless SKYFARER_TLS=off.

One config for both modes: 8443 with the certificate from tls.py by default,
8080 without TLS only when SKYFARER_TLS=off puts a TLS proxy in front. The
setup code and the sign-in throttle live in Postgres, so workers share them.
"""

import os
import ssl

import settings
import tls
import log_redact

# Refuse to start before any worker forks. A worker that exits on a bad key
# makes the master respawn it forever, so the socket looks open and requests hang.
_key_problem = settings.secret_key_problem()
if _key_problem:
    raise SystemExit(_key_problem)

wsgi_app = "wsgi:app"
workers = int(os.getenv("DASHBOARD_WORKERS", "2"))
threads = 8
accesslog = "-"
# The calendar link carries its token in the path; keep it out of the access log (#52).
log_redact.install("gunicorn.access")
bind = [f"0.0.0.0:{8443 if tls.enabled() else 8080}"]


def post_fork(server, worker):
    # Lets tls.reload() know its parent is gunicorn's master.
    os.environ["SKYFARER_UNDER_GUNICORN"] = "1"


if tls.enabled():
    certfile = tls.cert_path()
    keyfile = tls.key_path()

    def ssl_context(conf, default_ssl_context_factory):
        ctx = default_ssl_context_factory()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx
