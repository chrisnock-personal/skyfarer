FROM python:3.12-slim

LABEL org.opencontainers.image.title="Skyfarer" \
      org.opencontainers.image.description="Watches cloud provider status pages for incidents in your regions"

RUN apt-get update && \
    apt-get install -y --no-install-recommends libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY poller.py feeds.py db.py dashboard.py history.py notifiers.py providers.py retention.py settings.py admin.py api.py api_errors.py oidc.py cli.py skyfarer_mcp.py wsgi.py tls.py quiet.py custom_feeds.py log_redact.py calendar_feed.py catalogue.py gunicorn.conf.py entrypoint.sh ./
COPY docs/openapi.json docs/openapi.json
COPY templates/ templates/
COPY static/ static/
COPY pyproject.toml ./
RUN pip install --no-cache-dir .

# The dashboard writes its HTTPS certificate here; keep it apart from pgdata.
# Run unprivileged so a dashboard bug can't read other users' files.
RUN useradd --system --uid 10001 --home /app skyfarer \
 && mkdir -p /certs && chown skyfarer /certs && chmod 700 /certs
USER skyfarer

ENV PYTHONUNBUFFERED=1
EXPOSE 8443
# Default: continuous poll loop.  Override with --once or --dry-run.
# docker-compose.yml runs the dashboard with ./entrypoint.sh instead.
ENTRYPOINT ["python", "-u", "poller.py"]
