#!/bin/sh
# Make the self-signed certificate on first start (unless TLS is off), then
# run the dashboard under gunicorn. Its control socket is off: certificate
# changes use SIGHUP to the master instead.
set -e
python -u tls.py --ensure
exec gunicorn --config gunicorn.conf.py --no-control-socket
