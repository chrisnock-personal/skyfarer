"""
wsgi.py
~~~~~~~
The dashboard under a production web server (gunicorn, as docker-compose.yml
runs it). The first-run setup code and the sign-in throttle are in Postgres,
so several workers – or several replicas – share them safely.

    gunicorn --config gunicorn.conf.py
"""

from dashboard import app, configure_app

configure_app()

__all__ = ["app"]
