"""GH #52: keep the calendar feed token out of the request logs.

The feed link is /calendar/<token>.ics. The web server logs the request path, so the
token would be written to the access log. This filter replaces the token in any
log line from the named loggers before it is written."""
import logging
import re

CALENDAR_PATH = re.compile(r"/calendar/[^\s/?\"']+")
HIDDEN = "/calendar/[link hidden]"


def redact(text: str) -> str:
    return CALENDAR_PATH.sub(HIDDEN, text)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, dict):
            record.args = {k: redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
        elif isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        return True


def install(*names: str) -> None:
    """Add the filter to each named logger, once."""
    for name in names:
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactFilter) for f in logger.filters):
            logger.addFilter(RedactFilter())
