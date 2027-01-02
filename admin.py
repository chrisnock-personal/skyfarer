"""
admin.py
~~~~~~~~
Sign-in, accounts and the settings pages of the dashboard.

Everyone signs in. Admins see and change everything; viewers see the
dashboard only. The first visit with no accounts asks for the setup code that
the dashboard prints to its log, so whoever reaches it first can't simply
claim the admin account.
"""

from __future__ import annotations

import logging
import math
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit

import psycopg2
from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)

import api
import api_errors
import catalogue
import custom_feeds
import db
import feeds
import history
import notifiers
import retention
import oidc
import quiet
import settings
import tls

log = logging.getLogger("skyfarer.dashboard")

bp = Blueprint("admin", __name__)

OPEN_ENDPOINTS = {"admin.login", "admin.setup", "admin.welcome",
                  "admin.oidc_login", "admin.oidc_callback"}
ALWAYS_OPEN = {"static", "healthz"}

FAILURE_LIMIT = 5
FAILURE_WINDOW = 15 * 60
API_RATE_WINDOW = 60
API_TOKEN_LIMIT = int(os.getenv("SKYFARER_API_RATE_LIMIT", "120"))
API_IP_LIMIT = int(os.getenv("SKYFARER_API_IP_RATE_LIMIT", "300"))
_bootstrapped: list[bool] = []


def _ensure_bootstrapped(conn) -> None:
    """Import .env settings once, then create the first admin if the
    environment asks for one. Safe when several workers start together."""
    if _bootstrapped:
        return
    settings.bootstrap()
    try:
        settings.headless_bootstrap(conn)
    except ValueError as exc:
        # A weak SKYFARER_BOOTSTRAP_ADMIN_PASSWORD mustn't take the whole
        # dashboard down: say why, and leave the setup page to do it instead.
        log.error("SKYFARER_BOOTSTRAP_ADMIN_PASSWORD wasn't used: %s", exc)
    _bootstrapped.append(True)


# ─── Guard: every request ───────────────────────────────────────────────────

def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@bp.app_context_processor
def _template_globals():
    return {"csrf_token": csrf_token, "current_user": g.get("user")}


def _api_guard():
    """Bearer auth for /api/v1. Kept in the shared guard so the API and the
    HTML pages resolve the same user, role and settings on every request."""
    if request.endpoint in ("api.openapi", "api.bootstrap"):
        return None
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or not header[7:].strip():
        return api_errors.problem(401, "Send a bearer token in Authorization.",
                                  code="missing-token",
                                  headers={"WWW-Authenticate": "Bearer"})
    with db.get_conn() as conn:
        _ensure_bootstrapped(conn)
        settings.apply(conn)
        if settings.user_count(conn) == 0:
            return api_errors.problem(503, "Skyfarer has no accounts yet; run setup first.",
                                      code="not-installed")
        record = settings.api_token(conn, header[7:].strip())
        if record is None:
            return api_errors.problem(401, "That API token is invalid or revoked.",
                                      code="bad-token",
                                      headers={"WWW-Authenticate": "Bearer"})
        for bucket, limit in ((f"token:{record['token_id']}", API_TOKEN_LIMIT),
                              (f"ip:{request.remote_addr}", API_IP_LIMIT)):
            allowed, retry = db.api_rate_limit(conn, bucket, limit, API_RATE_WINDOW)
            if not allowed:
                return api_errors.problem(429, "Too many requests. Slow down and try again.",
                                          code="rate-limited", headers={"Retry-After": str(retry)})
        settings.touch_api_token(conn, record["token_id"])
    g.user = {k: record[k] for k in ("id", "email", "name", "role", "kind")}
    g.api_token = record["token_id"]
    g.api_scopes = set(record["scopes"] or [])
    return None


@bp.before_app_request
def guard():
    g.user = None
    if request.path.startswith("/api/v1"):
        return _api_guard()
    if request.endpoint in ALWAYS_OPEN or request.endpoint is None:
        return None
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "The form has expired. Go back, reload the page and try again.")
    with db.get_conn() as conn:
        _ensure_bootstrapped(conn)
        # apply() already loaded every value; keep them for the login page's
        # "sign in with SSO" check instead of reading them a second time.
        g.settings_values = settings.apply(conn)
        g.has_users = settings.user_count(conn) > 0
        if not g.has_users:
            if request.endpoint != "admin.setup":
                return redirect(url_for("admin.setup"))
            return None
        uid = session.get("uid")
        g.user = settings.user(conn, uid) if uid else None
    if request.endpoint in OPEN_ENDPOINTS:
        return None
    if g.user is None:
        session.pop("uid", None)
        return redirect(url_for("admin.login", next=_safe_next(request.full_path)))
    if request.blueprint == "admin" and g.user["role"] != "admin":
        abort(403)
    return None


def _safe_next(target: Optional[str]) -> str:
    """Only a path on this site. Browsers read "\\" as "/" and drop tabs and
    newlines, so "/\\evil.example" or "/\\t/evil.example" would leave the site."""
    if not target or not target.startswith("/") or target.startswith("//") \
            or _UNSAFE_NEXT.search(target):
        return "/"
    return target.rstrip("?")


_UNSAFE_NEXT = re.compile(r"[\\\x00-\x1f\x7f]")


def _sign_in(user_id: int) -> None:
    csrf = session.get("csrf")
    session.clear()
    session.permanent = True
    session["uid"] = user_id
    if csrf:
        session["csrf"] = csrf


def _actor() -> str:
    return g.user["name"] if g.get("user") else "Skyfarer"


def _oidc_available() -> bool:
    """Only offer SSO once there is an account and the settings would work."""
    if not g.get("has_users"):
        return False
    try:
        oidc.require_config(g.get("settings_values") or {})
        return True
    except oidc.OidcError:
        return False


# ─── Signing in ─────────────────────────────────────────────────────────────

@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect("/")
    error = None
    email = request.form.get("email", "").strip()[:254]
    nxt = _safe_next(request.values.get("next"))
    oidc_available = _oidc_available()
    if request.method == "POST":
        user = None
        bucket = f"{request.remote_addr}|{email.lower()}"
        with db.get_conn() as conn:
            # The lock and all three queries share this transaction, so the
            # workers can't each allow their own five attempts.
            db.lock_login(conn, bucket)
            if db.login_failures(conn, bucket, FAILURE_WINDOW) >= FAILURE_LIMIT:
                error = "Too many attempts. Wait 15 minutes, or ask an admin for a setup link."
            else:
                user = settings.check_login(conn, email, request.form.get("password", ""))
                if user:
                    db.login_succeeded(conn, bucket)
                else:
                    db.login_failed(conn, bucket)
                    error = "That email and password don't match an account."
        if user:
            _sign_in(user["id"])
            return redirect(nxt)
    return render_template("login.html", error=error, email=email, next=nxt,
                           oidc_available=oidc_available)


@bp.get("/oidc/login")
def oidc_login():
    """Start the authorization-code flow, with PKCE and an anti-replay state."""
    nxt = _safe_next(request.args.get("next"))
    with db.get_conn() as conn:
        values = settings.load(conn)
        try:
            meta = oidc.discovery(values)
        except oidc.OidcError as err:
            flash(str(err), "bad")
            return redirect(url_for("admin.login", next=nxt))
    verifier, state, nonce = (secrets.token_urlsafe(48), secrets.token_urlsafe(32),
                              secrets.token_urlsafe(32))
    callback_url = oidc.redirect_uri(values, url_for("admin.oidc_callback", _external=True))
    session["oidc_state"] = state
    session["oidc_nonce"] = nonce
    session["oidc_verifier"] = verifier
    session["oidc_redirect_uri"] = callback_url
    session["oidc_next"] = nxt
    log.info("Starting OIDC sign-in with %s", values["OIDC_ISSUER"].strip())
    return redirect(oidc.authorization_url(values, state=state, nonce=nonce,
                                           verifier=verifier, redirect=callback_url, meta=meta))


@bp.get("/oidc/callback")
def oidc_callback():
    """Finish the flow: exchange the code, verify the token, map the role."""
    nxt = _safe_next(session.pop("oidc_next", None) or request.args.get("next"))
    state = session.get("oidc_state", "")
    verifier = session.pop("oidc_verifier", "")
    nonce = session.pop("oidc_nonce", "")
    callback_url = session.pop("oidc_redirect_uri", "")
    session.pop("oidc_state", None)
    if request.args.get("error"):
        flash(f"The identity provider refused the sign-in: "
              f"{request.args['error']}.", "bad")
        return redirect(url_for("admin.login", next=nxt))
    code = request.args.get("code", "")
    if not state or not verifier or not nonce or not code \
            or not secrets.compare_digest(state, request.args.get("state", "")):
        flash("The sign-in request expired or was altered. Try again.", "bad")
        return redirect(url_for("admin.login", next=nxt))

    with db.get_conn() as conn:
        values = settings.load(conn)
        try:
            meta = oidc.discovery(values)
            tokens = oidc.exchange_code(values, code, verifier, callback_url, meta)
            claims = oidc.identity(values, tokens, nonce, meta)
            role = oidc.role_for(claims, values)
            if role is None:
                raise oidc.OidcError("This account isn't mapped to a Skyfarer role.")
            email = str(claims["email"]).strip().lower()
            sub_id = oidc.subject(claims)
            person = settings.user_by_email(conn, email)
            if person:
                if person["kind"] == "service":
                    raise oidc.OidcError("Service accounts can't sign in. Use a "
                                         "human account for single sign-on.")
                linked = person.get("oidc_subject")
                if linked and linked != sub_id:
                    raise oidc.OidcError("This Skyfarer account is linked to a "
                                         "different single sign-on identity.")
                if not linked and not oidc.truthy(
                        values.get("OIDC_REQUIRE_VERIFIED_EMAIL"), True):
                    # An unverified email is only a claim: it mustn't open
                    # an existing account, such as the first admin's.
                    raise oidc.OidcError("Existing accounts can only be linked to "
                                         "single sign-on when verified emails are "
                                         "required.")
                user_id = person["id"]
                if person["role"] != role:
                    reason = settings.set_role(conn, user_id, role, "SSO")
                    if reason:
                        raise oidc.OidcError(reason)
            else:
                if not oidc.truthy(values.get("OIDC_CREATE_USERS"), True):
                    raise oidc.OidcError("An admin must add your account before "
                                         "you can use single sign-on.")
                user_id = settings.create_user(conn, email, oidc.display_name(claims),
                                               role, "SSO", sso=True).user_id
            settings.record_sso_login(conn, user_id, sub_id)
        except oidc.OidcError as err:
            flash(str(err), "bad")
            return redirect(url_for("admin.login", next=nxt))
    log.info("Signed in %s through OIDC as %s", email, role)
    _sign_in(user_id)
    return redirect(nxt)


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


_logged_code: list[str] = []


def _the_setup_code(conn) -> str:
    code = db.setup_code(conn)
    # Log once per worker process, not just when the code is made: a worker
    # (or the container) may have restarted since another one generated it.
    # Not on every visit, so anonymous page loads can't flood the log.
    if code in _logged_code:
        return code
    _logged_code[:] = [code]
    log.warning("First run: no accounts yet. Open the dashboard and enter this "
                "setup code to create the first admin: %s", code)
    return code


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    with db.get_conn() as conn:
        if settings.user_count(conn):
            return redirect(url_for("admin.login"))
        summary = settings.imported_summary(conn)
        code = _the_setup_code(conn)
        error = None
        form = request.form
        if request.method == "POST":
            problem = settings.password_problem(form.get("password", ""))
            if not secrets.compare_digest(form.get("code", "").strip().lower(), code):
                error = "That isn't the setup code. It's in the dashboard's log."
            elif not form.get("name", "").strip() or "@" not in form.get("email", ""):
                error = "Enter your name and email."
            elif problem:
                error = problem
            else:
                # setup_code() took the advisory lock for this transaction, so
                # no other worker can create the first admin while we do.
                if settings.user_count(conn):
                    return redirect(url_for("admin.login"))
                new = settings.create_user(conn, form["email"], form["name"], "admin",
                                           "Skyfarer", password=form["password"])
                db.clear_setup_code(conn)
                _sign_in(new.user_id)
                flash("Your admin account is ready. These settings came from .env; "
                      "from now on, change them here.", "ok")
                return redirect(url_for("admin.providers"))
    return render_template("setup.html", error=error, summary=summary, form=form)


@bp.route("/welcome/<token>", methods=["GET", "POST"])
def welcome(token: str):
    with db.get_conn() as conn:
        person = settings.user_by_token(conn, token)
    if not person:
        return render_template("welcome.html", expired=True, person=None, error=None), 404
    error = None
    if request.method == "POST":
        error = settings.password_problem(request.form.get("password", ""),
                                          request.form.get("confirm", ""))
        if not error:
            with db.get_conn() as conn:
                settings.set_password(conn, person["id"], request.form["password"])
                settings.history_add(conn, person["name"], "Set a password from a setup link")
            _sign_in(person["id"])
            return redirect("/")
    return render_template("welcome.html", expired=False, person=person, error=error)


# ─── Settings: providers ────────────────────────────────────────────────────

def effective(values: dict, key: str) -> str:
    """A setting's value, or its default when nothing is stored."""
    if key in values:
        return values[key]
    if key.endswith("_ENABLED"):
        return "true"
    f = settings.FIELDS.get(key)
    return f.default if f else ""


def _changes(values: dict, proposed: dict) -> dict:
    return {k: v for k, v in proposed.items() if v is None or v != effective(values, k)}


def _next_poll(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(polled_at) FROM poll_log")
        last = cur.fetchone()[0]
    try:
        interval = int(effective(settings.load(conn), "POLL_INTERVAL_SECONDS"))
    except ValueError:
        interval = 300
    if not last:
        return "from its next poll"
    nxt = last + timedelta(seconds=interval)
    if nxt < datetime.now(timezone.utc):
        return "from its next poll"
    return f"from its next poll, at {nxt:%H:%M} UTC"


def _saved_message(conn, lines: list[str]) -> None:
    if not lines:
        flash("Nothing changed.", "info")
        return
    flash(f"Saved {len(lines)} change{'s' if len(lines) != 1 else ''}. "
          f"The poller uses {'it' if len(lines) == 1 else 'them'} {_next_poll(conn)}.", "ok")


@bp.get("/settings")
def settings_home():
    return redirect(url_for("admin.providers"))


def _reserved_names() -> list[str]:
    return [*feeds.PROVIDER_NAMES, *(p.label for p in settings.PROVIDERS)]


def _save_feeds(conn, form) -> list[str]:
    """The added feeds' part of the providers form."""
    added, lines = custom_feeds.rows(conn), []
    for row in added:
        key = f"feed-{row['id']}"
        if str(row["id"]) not in form.getlist("feed"):
            continue  # added since the page was opened
        name = " ".join(form.get(f"{key}-name", "").split())
        if name != row["name"]:
            others = [r["name"] for r in added if r["id"] != row["id"]]
            problem = custom_feeds.name_problem(name, others, _reserved_names())
            if problem:
                flash(f"{problem} {row['name']} keeps its name.", "bad")
                name = row["name"]
        known, chosen = form.getlist(f"{key}-known"), form.getlist(f"{key}-part")
        if not known:  # no component list to choose from
            chosen = row["selected"]
        elif set(known) <= set(chosen):
            chosen = ["*"]
        changed = custom_feeds.update(conn, row, name=name,
                                      enabled=bool(form.get(f"{key}-enabled")),
                                      selected=chosen)
        for what in changed:
            settings.history_add(conn, _actor(), what)
        row["name"] = name
        lines += changed
    return lines


def _feed_card(row: dict, feed_errors: dict, last) -> dict:
    everything = "*" in row["selected"]
    if not row["enabled"]:
        health, tone = "Off", "muted"
    elif not row["selected"]:
        health, tone = "Nothing selected", "warn"
    elif not last or last[0] < row["created_at"]:
        health, tone = "Not read yet", "muted"
    elif row["name"] in feed_errors:
        health, tone = "Feed error", "bad"
    else:
        health, tone = "Feed OK", "good"
    names = row["components"]
    if not everything:  # keep a chosen one the feed no longer lists
        names = list(dict.fromkeys([*names, *row["selected"]]))
    address = row["url"].split("://", 1)[-1]
    return {"id": row["id"], "name": row["name"], "on": row["enabled"],
            "health": health, "tone": tone, "error": feed_errors.get(row["name"], ""),
            "address": address,
            "parts": [(n, everything or n in row["selected"]) for n in names]}


@bp.post("/settings/providers/feeds/check")
def feed_check():
    try:
        custom_feeds.probe(request.form.get("address", ""))
    except feeds.FeedProblem as exc:
        return jsonify({"found": False, "message": str(exc)})
    return jsonify({"found": True, "message": "Feed found"})


@bp.post("/settings/providers/feeds")
def feed_add():
    try:
        found = custom_feeds.probe(request.form.get("address", ""))
        with db.get_conn() as conn:
            name = custom_feeds.add(conn, found, _reserved_names())
            settings.history_add(conn, _actor(), f"Status feed {name} added")
            flash(f"Feed found. {name} added; the poller reads it {_next_poll(conn)}.", "ok")
    except feeds.FeedProblem as exc:
        flash(str(exc), "bad")
    return redirect(url_for("admin.providers"))


@bp.post("/settings/providers/feeds/<int:feed_id>/remove")
def feed_remove(feed_id: int):
    with db.get_conn() as conn:
        name = custom_feeds.remove(conn, feed_id)
        if name is None:
            abort(404)
        settings.history_add(conn, _actor(), f"Status feed {name} removed")
    flash(f"{name} removed.", "ok")
    return redirect(url_for("admin.providers"))


@bp.route("/settings/providers", methods=["GET", "POST"])
def providers():
    with db.get_conn() as conn:
        unreadable: set = set()
        values = settings.load(conn, unreadable)
        if request.method == "POST":
            form = request.form
            proposed = {}
            for p in settings.PROVIDERS:
                proposed[p.enabled_key] = "true" if form.get(p.enabled_key) else "false"
                if p.name == "Datadog":
                    # One site, picked from the list; anything else means none.
                    site = form.get(p.key, "").strip()
                    proposed[p.key] = site if site in feeds.DATADOG_SITES else ""
                else:
                    proposed[p.key] = settings.join_list(settings.split_list(form.get(p.key, "")))
                if p.discovers:
                    if form.get(f"remove_{p.api_key_key}"):
                        proposed[p.api_key_key] = None
                    elif form.get(p.api_key_key, "").strip():
                        proposed[p.api_key_key] = form[p.api_key_key].strip()
            proposed["FILTER_KEYWORDS"] = settings.join_list(
                settings.split_list(form.get("FILTER_KEYWORDS", "")))
            interval = form.get("POLL_INTERVAL_SECONDS", "")
            if interval in dict(settings.FIELDS["POLL_INTERVAL_SECONDS"].options) or \
                    interval == effective(values, "POLL_INTERVAL_SECONDS"):
                proposed["POLL_INTERVAL_SECONDS"] = interval
            stale = form.get("AWS_STALE_DAYS", "").strip()
            if feeds.parse_days(stale):
                proposed["AWS_STALE_DAYS"] = str(feeds.parse_days(stale))
            elif stale:
                flash("The AWS quiet period must be a whole number of days from 1 to "
                      f"{feeds.AWS_STALE_DAYS_MAX}. It wasn't changed.", "bad")
            for key, label in (("SKYFARER_LOG_MAX_MB", "poll log size cap"),
                               ("SKYFARER_SAVED_MAX_MB", "finished notifications size cap")):
                raw_mb = form.get(key, "").strip()
                parsed_mb = retention.parse_mb(raw_mb)
                if parsed_mb is not None:
                    proposed[key] = str(parsed_mb)
                elif raw_mb:
                    flash(f"The {label} must be a whole number of MB from 1 to "
                          f"{retention.MB_MAX}. It wasn't changed.", "bad")
            lines = settings.save(conn, _changes(values, proposed), _actor())
            lines += _save_feeds(conn, form)
            _saved_message(conn, lines)
            return redirect(url_for("admin.providers"))

        with conn.cursor() as cur:
            cur.execute("SELECT polled_at, feed_errors FROM poll_log ORDER BY polled_at DESC LIMIT 1")
            last = cur.fetchone()
        discovered = db.provider_resources(conn)
        secrets = settings.secret_meta(conn)
        added = custom_feeds.rows(conn)
    feed_errors = {}
    for part in ((last[1] if last else "") or "").split("; "):
        name, _, reason = part.partition(": ")
        if name:
            feed_errors[name] = reason
    cards = []
    for p in settings.PROVIDERS:
        regions = settings.split_list(values.get(p.key, ""))
        found = discovered.get(p.name, {})
        on = effective(values, p.enabled_key) == "true"
        api_error = feed_errors.get(f"{p.name} API", "")
        if not on:
            health, tone = "Off", "muted"
        elif api_error:
            health, tone = "Account API error", "bad"
        elif not regions and not found:
            health, tone = ("No site", "warn") if p.name == "Datadog" else ("No regions", "warn")
        elif p.name in feed_errors:
            health, tone = "Feed error", "bad"
        elif last:
            health, tone = "Feed OK", "good"
        else:
            health, tone = "Not read yet", "muted"
        cards.append({"p": p, "on": on, "regions": regions, "health": health, "tone": tone,
                      "error": feed_errors.get(p.name, "") or api_error,
                      "discovered": ", ".join(f"{r} ({n})" for r, n in sorted(found.items())),
                      "suggestions": [s for s in p.suggestions if s not in regions]})
    current_interval = effective(values, "POLL_INTERVAL_SECONDS")
    options = list(settings.FIELDS["POLL_INTERVAL_SECONDS"].options)
    if current_interval not in dict(options):
        options.insert(0, (current_interval, f"{current_interval} seconds"))
    return render_template("settings_providers.html", cards=cards,
                           feed_cards=[_feed_card(r, feed_errors, last) for r in added],
                           datadog_sites=feeds.DATADOG_SITES,
                           catalogue=catalogue.marked(r["url"] for r in added),
                           catalogue_tags=catalogue.TAGS,
                           keywords=settings.split_list(values.get("FILTER_KEYWORDS", "")),
                           interval=current_interval, interval_options=options,
                           stale_days=effective(values, "AWS_STALE_DAYS"),
                           stale_max=feeds.AWS_STALE_DAYS_MAX,
                           log_max_mb=effective(values, "SKYFARER_LOG_MAX_MB"),
                           saved_max_mb=effective(values, "SKYFARER_SAVED_MAX_MB"),
                           mb_max=retention.MB_MAX,
                           secrets=secrets, unreadable=unreadable,
                           api_help={f.key: f.help for f in settings.PROVIDER_API_KEY_FIELDS},
                           last_poll=last[0] if last else None)


# ─── Settings: HTTPS certificate ───────────────────────────────────────────

def _pem_field(name: str) -> bytes:
    upload = request.files.get(name)
    if upload and upload.filename:
        return upload.read(256 * 1024)
    return request.form.get(name + "_text", "").strip().encode()


def _tls_page(error: str = "", status: int = 200):
    info, read_error = None, ""
    if tls.enabled():
        try:
            info = tls.describe()
        except (OSError, ValueError) as exc:
            read_error = f"Can't read the current certificate ({type(exc).__name__})."
    return render_template("settings_tls.html", enabled=tls.enabled(), info=info,
                           error=error, read_error=read_error,
                           has_previous=tls.has_previous()), status


@bp.get("/settings/tls")
def tls_page():
    return _tls_page()


@bp.post("/settings/tls")
def tls_save():
    if not tls.enabled():
        return _tls_page("TLS is switched off (SKYFARER_TLS=off). Put HTTPS in front of Skyfarer.", 400)
    form = request.form
    error, what = "", ""
    if form.get("restore"):
        if tls.restore_previous():
            what = "Restored the previous HTTPS certificate"
        else:
            error = "There's no previous certificate to restore."
    elif form.get("self_signed"):
        tls.regenerate_self_signed()
        what = "Made a new self-signed HTTPS certificate"
    else:
        cert_pem = _pem_field("cert")
        key_pem = _pem_field("key")
        chain_pem = _pem_field("chain")
        if not cert_pem or not key_pem:
            error = "Choose or paste both a certificate and its private key."
        else:
            bundle = cert_pem + (b"\n" + chain_pem if chain_pem else b"")
            error = tls.check(bundle, key_pem) or ""
            if not error:
                try:
                    tls.install(bundle, key_pem)
                except OSError as exc:
                    error = f"Couldn't write the certificate: {exc}"
                else:
                    what = "Installed an uploaded HTTPS certificate"
    if error:
        return _tls_page(error, 400)
    with db.get_conn() as conn:
        settings.history_add(conn, _actor(), what)
    flash("HTTPS certificate updated. New browser sessions use it at once.", "ok")
    return redirect(url_for("admin.tls_page"))


# ─── Settings: single sign-on ───────────────────────────────────────────────

@bp.route("/settings/sso", methods=["GET", "POST"])
def sso():
    with db.get_conn() as conn:
        unreadable: set = set()
        values = settings.load(conn, unreadable)
        errors: list[str] = []
        if request.method == "POST":
            form = request.form
            proposed = {}
            for f in settings.OIDC_FIELDS:
                if f.kind == "bool":
                    proposed[f.key] = "true" if form.get(f.key) else "false"
                elif f.kind == "list":
                    proposed[f.key] = settings.join_list(
                        settings.split_list(form.get(f.key, "")))
                elif f.kind == "secret":
                    if form.get(f"remove_{f.key}"):
                        proposed[f.key] = None
                    elif form.get(f.key, "").strip():
                        proposed[f.key] = form[f.key].strip()
                else:
                    proposed[f.key] = form.get(f.key, "").strip()
            baseline = set(settings.check(conn, {}))
            errors = [e for e in settings.check(conn, proposed) if e not in baseline]
            # Show sign-in problems even if this page is where they're fixed:
            # the shared check hides pre-existing errors so other pages can
            # still save unrelated changes.
            trial = dict(values)
            for key, value in proposed.items():
                if value is None:
                    trial.pop(key, None)
                else:
                    trial[key] = value
            if oidc.enabled(trial):
                try:
                    oidc.require_config(trial)
                except oidc.OidcError as err:
                    errors.append(str(err))
            errors = list(dict.fromkeys(errors))
            if not errors:
                lines = settings.save(conn, _changes(values, proposed), _actor())
                _saved_message(conn, lines)
                return redirect(url_for("admin.sso"))
        secrets = settings.secret_meta(conn)
    return render_template("settings_sso.html", errors=errors,
                           fields={f.key: f for f in settings.OIDC_FIELDS},
                           field_list=settings.OIDC_FIELDS,
                           values=values, effective=effective,
                           secrets=secrets, unreadable=unreadable)


# ─── Settings: SLA targets ──────────────────────────────────────────────────

@bp.route("/settings/sla", methods=["GET", "POST"])
def sla():
    errors: list[str] = []
    submitted = request.form if request.method == "POST" else None
    with db.get_conn() as conn:
        values = settings.load(conn)
        if request.method == "POST":
            proposed = {}
            for p in settings.PROVIDERS:
                key = history.target_key(p.name)
                raw = request.form.get(key, "").strip()
                if not raw:
                    if key in values:
                        proposed[key] = None
                    continue
                try:
                    value = float(raw)
                except ValueError:
                    errors.append(f"{p.label}: enter a percentage, such as 99.90.")
                    continue
                if not 0 <= value <= 100:
                    errors.append(f"{p.label}: the target must be between 0 and 100%.")
                    continue
                if history.target_refused(value):
                    errors.append(f"{p.label}: use at most four decimal places, such as 99.999.")
                    continue
                if abs(value - history.target_value(values, p.name)) >= 1e-9:
                    proposed[key] = history.target_text(value)
            if errors:
                conn.rollback()
            else:
                _saved_message(conn, settings.save(conn, proposed, _actor()))
                return redirect(url_for("admin.sla"))

    cards = []
    for p in settings.PROVIDERS:
        key = history.target_key(p.name)
        cards.append({"p": p, "key": key,
                      "value": (submitted.get(key, "") if submitted is not None
                                else values.get(key, "")),
                      "effective": history.target_value(values, p.name),
                      "placeholder": history.target_text(history.target_value(values, p.name)),
                      "custom": key in values})
    return render_template("settings_sla.html", cards=cards, errors=errors,
                           default=history.DEFAULT_TARGET)


# ─── Settings: channels and webhooks ────────────────────────────────────────

def _channel_summary(cid: str, values: dict) -> str:
    v = lambda k: values.get(k, "")  # noqa: E731
    if cid == "zendesk" and v("ZENDESK_SUBDOMAIN"):
        return f"{v('ZENDESK_SUBDOMAIN')}.zendesk.com · as {v('ZENDESK_EMAIL') or 'nobody yet'}"
    if cid == "servicenow" and v("SERVICENOW_INSTANCE"):
        host = urlsplit(notifiers.servicenow_url(v("SERVICENOW_INSTANCE"))).netloc
        auth = "OAuth token" if v("SERVICENOW_TOKEN") else "user and password"
        return f"{host} · {auth}"
    if cid == "jsm" and v("JSM_SITE"):
        host = urlsplit(notifiers.jsm_url(v("JSM_SITE"))).netloc
        return f"{host} · project {v('JSM_PROJECT') or 'not set'}"
    if cid == "freshdesk" and v("FRESHDESK_DOMAIN"):
        host = urlsplit(notifiers.freshdesk_url(v("FRESHDESK_DOMAIN"))).netloc
        return f"{host} · from {v('FRESHDESK_REQUESTER_EMAIL') or 'nobody yet'}"
    if cid == "freshservice" and v("FRESHSERVICE_DOMAIN"):
        host = urlsplit(notifiers.freshservice_url(v("FRESHSERVICE_DOMAIN"))).netloc
        return f"{host} · from {v('FRESHSERVICE_REQUESTER_EMAIL') or 'nobody yet'}"
    if cid == "pushover" and v("PUSHOVER_USER"):
        return f"priority {effective(values, 'PUSHOVER_PRIORITY')} for new incidents"
    if cid == "pagerduty" and v("PAGERDUTY_ROUTING_KEY"):
        return f"Events API v2 · severity {effective(values, 'PAGERDUTY_SEVERITY')}"
    if cid == "teams" and v("TEAMS_WEBHOOK_URL"):
        return "Workflows webhook"
    if cid == "email" and v("EMAIL_SMTP_HOST"):
        n = len(settings.split_list(v("EMAIL_TO")))
        return f"{v('EMAIL_SMTP_HOST')} · {n} recipient{'s' if n != 1 else ''}"
    if cid == "snmp" and v("SNMP_TRAP_TARGETS"):
        n = len(settings.split_list(v("SNMP_TRAP_TARGETS")))
        return f"v2c traps to {n} receiver{'s' if n != 1 else ''}"
    return "Not set up yet"


def _health() -> dict:
    return {c["channel"]: c for c in current_app.config["CHANNEL_HEALTH"]()}


@bp.get("/settings/channels")
def channels(submitted: Optional[dict] = None, open_id: Optional[str] = None,
             errors: Optional[list] = None):
    open_id = open_id or request.args.get("open", "")
    unreadable: set = set()
    with db.get_conn() as conn:
        values = settings.load(conn, unreadable)
        meta = settings.secret_meta(conn)
        hooks = settings.webhooks(conn, values, unreadable=unreadable)
        pause = _pause_view(conn)
    health = _health()
    enabled = set(notifiers.enabled_channels())

    def status(channel_id: str, on: bool, configured: bool, started: bool = True) -> dict:
        if not on:
            return {"status": "Off", "tone": "muted", "detail": ""}
        if not started:
            return {"status": "Not set up", "tone": "muted", "detail": ""}
        if not configured:
            return {"status": "Incomplete", "tone": "warn", "detail": ""}
        h = health.get(channel_id) or {}
        return {"status": h.get("status", "Idle"), "tone": h.get("tone", "muted"),
                "detail": h.get("detail", "")}

    def stored(key: str) -> Optional[str]:
        m = meta.get(key)
        if not m:
            return None
        if key in unreadable:
            return "can't be read: SKYFARER_SECRET_KEY has changed since it was set. Enter it again"
        return f"set {m['updated_at']:%d %b %Y} by {m['updated_by'] or 'Skyfarer'}"

    groups = []
    for group, title, blurb in (
            ("tickets", "Tickets", "One ticket per incident, updated as the provider posts, "
                                   "and closed or resolved when it ends."),
            ("alerts", "Alerts", "Messages to people and systems, filtered by the alert rules above.")):
        cards = []
        for c in settings.CHANNELS:
            if c.group != group:
                continue
            on = effective(values, c.enabled_key) == "true"
            sub = (submitted or {}).get(c.id)
            fields = []
            for f in c.fields:
                value = sub.get(f.key, "") if sub is not None and f.kind != "secret" else \
                    effective(values, f.key)
                if f.kind == "list":
                    value = ", ".join(settings.split_list(value))
                fields.append({"f": f, "value": value, "stored": stored(f.key) if f.kind == "secret" else None,
                               "bad": f.key in unreadable,
                               "checked": (sub.get(f.key) if sub is not None else value == "true")})
            window = _window_for(c.id, (submitted or {}).get(c.id), pause["windows"])
            cards.append({"id": c.id, "name": c.name, "on": on, "fields": fields,
                          "quiet": window if group == "alerts" else None,
                          "summary": _channel_summary(c.id, values)
                                     + _quiet_summary(pause["windows"].get(c.id)),
                          **status(c.id, on, c.id in enabled,
                                   any(f.key in values for f in c.fields
                                       if f.default == "" and f.kind != "bool"))})
        groups.append({"id": group, "title": title, "blurb": blurb, "cards": cards})

    hook_cards = []
    for w in hooks:
        h = w["hook"]
        sub = (submitted or {}).get(h.channel)
        src = sub if sub is not None else None
        url = urlsplit(h.url)
        window = _window_for(h.channel, sub, pause["windows"])
        hook_cards.append({
            "id": w["id"], "channel": h.channel, "on": w["enabled"],
            "quiet_from": window.get("from", ""), "quiet_to": window.get("to", ""),
            "name": src.get("name", "") if src else h.name,
            "url": src.get("url", "") if src else h.url,
            "method": src.get("method", "") if src else h.method,
            "events": src.getlist("events") if src else h.events,
            "template": src.get("template", "") if src else h.template,
            "content_type": src.get("content_type", "") if src else h.content_type,
            "headers_stored": stored(settings.webhook_secret_key(w["id"], "headers")),
            "secret_stored": stored(settings.webhook_secret_key(w["id"], "secret")),
            "headers_bad": settings.webhook_secret_key(w["id"], "headers") in unreadable,
            "secret_bad": settings.webhook_secret_key(w["id"], "secret") in unreadable,
            "summary": f"{h.method} to {url.netloc or h.url}"
                       + (" · " + ", ".join(h.events) if h.events else " · follows the alert rules")
                       + (" · signed" if h.secret else "")
                       + _quiet_summary(pause["windows"].get(h.channel)),
            **status(h.channel, w["enabled"], h.channel in enabled)})
        if w["unreadable"] and w["enabled"]:
            hook_cards[-1].update(status="Secret unreadable", tone="bad")

    now = datetime.now(timezone.utc)
    names = [(c["id"], c["name"]) for g in groups if g["id"] == "alerts" for c in g["cards"]]
    names += [(h["channel"], h["name"]) for h in hook_cards]
    pause["channels"] = [{**pause["windows"][cid], "id": cid, "name": name,
                          "active": quiet.is_quiet(pause["windows"][cid], now)}
                         for cid, name in names if cid in pause["windows"]]
    rules = {"events": settings.split_list(effective(values, "NOTIFY_EVENTS")),
             "max_age": effective(values, "NOTIFY_MAX_AGE_HOURS"),
             "retry": effective(values, "NOTIFY_RETRY_HOURS"),
             "maintenance": effective(values, "NOTIFY_MAINTENANCE") == "true"}
    return render_template("settings_channels.html", groups=groups, hooks=hook_cards, rules=rules,
                           open_id=open_id, errors=errors or [], new_hook=(submitted or {}).get("new"),
                           fields_known=", ".join(notifiers.WEBHOOK_FIELDS),
                           events=notifiers.EVENTS, pause=pause)


def _pause_view(conn) -> dict:
    """The "Pause paging" card."""
    config, now = db.pause_settings(conn), datetime.now(timezone.utc)
    tz = quiet.zone(config.get("tz", ""))
    muted = [{"provider": p, "until": f"{end.astimezone(tz):%d %b %H:%M}"}
             for p, end in sorted(quiet.mutes(config, now).items())]
    return {"from": config.get("from", ""), "to": config.get("to", ""),
            "tz": quiet.zone_name(config.get("tz", "")), "active": quiet.is_quiet(config, now),
            "muted": muted, "providers": feeds.provider_names(),
            "windows": config.get("channels") or {},
            "held": db.held_alert_count(conn)}


def _save_pause(conn, config: dict, what: str) -> None:
    db.save_pause_settings(conn, config)
    settings.history_add(conn, _actor(), what)


def _quiet_summary(window: Optional[dict]) -> str:
    return f" · quiet {window['from']} to {window['to']}" if window else ""


def _window_for(channel: str, submitted, saved: dict) -> dict:
    """The times to show in a channel's form: what was just typed, else what's saved."""
    if submitted is not None and "quiet_from" in submitted:
        return {"from": submitted.get("quiet_from", ""), "to": submitted.get("quiet_to", "")}
    return saved.get(channel) or {}


def _quiet_error(form) -> list[str]:
    start, end = (form.get(k, "").strip() for k in ("quiet_from", "quiet_to"))
    if (start or end) and (quiet.clock(start) is None or quiet.clock(end) is None or start == end):
        return ["Quiet hours need two different times, or leave both empty."]
    return []


def _save_channel_quiet(conn, channel: str, name: str, form) -> bool:
    """Save one channel's quiet hours from its form. True if they changed."""
    if "quiet_from" not in form:
        return False
    start, end = (form.get(k, "").strip() for k in ("quiet_from", "quiet_to"))
    config = db.pause_settings(conn)
    windows = dict(config.get("channels") or {})
    old = windows.get(channel) or {}
    # Unchanged times keep their zone, even if saved from a browser elsewhere.
    if (old.get("from", ""), old.get("to", "")) == (start, end):
        return False
    if start:
        tz = quiet.zone_name(form.get("quiet_tz", "") or old.get("tz", ""))
        windows[channel] = {"from": start, "to": end, "tz": tz}
        what = f"{name} quiet hours set to {start} to {end} ({tz})"
    else:
        del windows[channel]
        what = f"{name} quiet hours turned off"
    config["channels"] = windows
    _save_pause(conn, config, what)
    flash(f"{what}.", "ok")
    return True


@bp.post("/settings/pause/quiet", endpoint="channel_quiet")
def quiet_save():
    start, end = (request.form.get(k, "").strip() for k in ("from", "to"))
    if (start or end) and (quiet.clock(start) is None or quiet.clock(end) is None or start == end):
        return channels(errors=["Quiet hours need two different times, or leave both empty."])
    with db.get_conn() as conn:
        config = db.pause_settings(conn)
        config.update({"from": start, "to": end})
        # The browser's zone; without scripts the saved one is kept.
        config["tz"] = quiet.zone_name(request.form.get("tz", "") or config.get("tz", ""))
        _save_pause(conn, config, f"Quiet hours set to {start} to {end} ({config['tz']})"
                    if start else "Quiet hours turned off")
    flash("Quiet hours saved." if start else "Quiet hours turned off.", "ok")
    return redirect(url_for("admin.channels") + "#pause")


@bp.post("/settings/pause/mute", endpoint="channel_mute")
def mute():
    provider = request.form.get("provider", "")
    if provider not in feeds.provider_names():
        abort(400, "Unknown provider.")
    now = datetime.now(timezone.utc)
    with db.get_conn() as conn:
        config = db.pause_settings(conn)
        muted = {p: end.isoformat() for p, end in quiet.mutes(config, now).items()}
        if request.form.get("unmute"):
            muted.pop(provider, None)
            what = f"{provider} unmuted"
        else:
            tz = quiet.zone_name(request.form.get("tz", "") or config.get("tz", ""))
            until = quiet.next_time(request.form.get("until", ""), tz, now)
            if until is None:
                return channels(errors=["Choose the time the mute ends."])
            config["tz"] = tz
            muted[provider] = until.isoformat()
            what = f"{provider} muted until {until:%d %b %H:%M} UTC"
        config["mutes"] = muted
        _save_pause(conn, config, what)
    flash(f"{what}.", "ok")
    return redirect(url_for("admin.channels") + "#pause")


@bp.post("/settings/rules")
def rules():
    form = request.form
    events = [e for e in notifiers.EVENTS if e in form.getlist("events")]
    proposed = {"NOTIFY_EVENTS": ",".join(events),
                "NOTIFY_MAINTENANCE": "true" if form.get("NOTIFY_MAINTENANCE") else "false"}
    errors = []
    for key in ("NOTIFY_MAX_AGE_HOURS", "NOTIFY_RETRY_HOURS"):
        raw = form.get(key, "").strip()
        try:
            number = float(raw)
            if not math.isfinite(number) or number < 0:
                raise ValueError
            proposed[key] = raw
        except ValueError:
            errors.append(f"{settings.FIELDS[key].label} must be a number of hours.")
    if not events and not errors:
        # GH #55: an empty list is stored as "not set", which falls back to opened and resolved.
        errors.append("Tick at least one alert event. With none ticked, alerts would still go to "
                      "opened and resolved.")
    if errors:
        return channels(errors=errors)
    with db.get_conn() as conn:
        values = settings.load(conn)
        _saved_message(conn, settings.save(conn, _changes(values, proposed), _actor()))
    return redirect(url_for("admin.channels"))


def _channel_or_404(cid: str) -> settings.Channel:
    c = settings.CHANNEL_BY_ID.get(cid)
    if not c:
        abort(404)
    return c


@bp.post("/settings/channels/<cid>")
def channel_save(cid: str):
    c = _channel_or_404(cid)
    form = request.form
    proposed: dict = {}
    for f in c.fields:
        if f.kind == "secret":
            if form.get(f"remove_{f.key}"):
                proposed[f.key] = None
            elif form.get(f.key, "").strip():
                proposed[f.key] = form[f.key].strip()
        elif f.kind == "bool":
            proposed[f.key] = "true" if form.get(f.key) else "false"
        elif f.kind == "list":
            proposed[f.key] = settings.join_list(settings.split_list(form.get(f.key, "")))
        elif f.kind == "select":
            value = form.get(f.key, "")
            if value in dict(f.options):
                proposed[f.key] = value
        else:
            proposed[f.key] = form.get(f.key, "").strip()
    # GH #56: an emptied list whose default is not empty would silently come back as the default.
    emptied = [f"{c.name} {f.label}" for f in c.fields if f.kind == "list" and f.default and not proposed.get(f.key)]
    if emptied:
        return channels(submitted={cid: form}, open_id=cid,
                        errors=[f"{label} cannot be empty. Enter at least one, or leave the field as it is."
                                for label in emptied])
    quiet_errors = _quiet_error(form) if c.group == "alerts" else []
    if quiet_errors:
        return channels(submitted={cid: form}, open_id=cid, errors=quiet_errors)
    with db.get_conn() as conn:
        values = settings.load(conn)
        changes = _changes(values, proposed)
        before = set(settings.check(conn, {}))
        new_errors = [e for e in settings.check(conn, changes) if e not in before]
        if new_errors:
            conn.rollback()
            return channels(submitted={cid: form}, open_id=cid, errors=new_errors)
        saved = settings.save(conn, changes, _actor())
        quiet_changed = c.group == "alerts" and _save_channel_quiet(conn, cid, c.name, form)
        if saved or not quiet_changed:
            _saved_message(conn, saved)
    return redirect(url_for("admin.channels", open=cid) + f"#ch-{cid}")


@bp.post("/settings/channels/<cid>/toggle")
def channel_toggle(cid: str):
    c = _channel_or_404(cid)
    with db.get_conn() as conn:
        values = settings.load(conn)
        on = effective(values, c.enabled_key) == "true"
        settings.save(conn, {c.enabled_key: "false" if on else "true"}, _actor())
        flash(f"{c.name} switched {'off' if on else 'on'}. The poller uses this {_next_poll(conn)}.", "ok")
    return redirect(url_for("admin.channels") + f"#ch-{cid}")


def _test_row(channel: str) -> dict:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {"id": 0, "incident_id": 0, "event": "opened", "channel": channel,
            "ticket_id": None, "ticket_ref": None, "payload": {
                "provider": "Skyfarer", "region": "test", "title": "Test from Skyfarer: please ignore",
                "summary": f"Sent by {_actor()} from Settings > Channels, to check this channel works.",
                "link": request.url_root.rstrip("/") + url_for("admin.channels"),
                "published": now, "updated": now, "noticed": now, "update_count": 0}}


def run_test(channel: str) -> tuple[bool, str]:
    """Send a test through a channel with its saved settings."""
    if channel not in notifiers.enabled_channels():
        return False, "Switch it on and fill in its settings, then save, before testing."
    sender = notifiers.sender_for(channel)
    row = _test_row(channel)
    started = time.monotonic()
    try:
        result = sender(row)
        if channel == "zendesk":
            sender({**row, "event": "resolved", "ticket_id": result})
            message = f"Test ticket #{result} opened and set to pending. Close it in Zendesk when you've seen it."
        elif channel == "servicenow":
            sender({**row, "event": "resolved", "ticket_ref": result["ref"]})
            message = (f"Test record {result['number'] or result['ref']} created and "
                       + ("resolved." if notifiers.SERVICENOW_RESOLVE else "given a closing note."))
        elif channel == "jsm":
            sender({**row, "event": "resolved", "ticket_ref": result["ref"]})
            message = (f"Test request {result['number']} created and "
                       + (f"resolved with “{notifiers.JSM_TRANSITION}”." if notifiers.JSM_RESOLVE
                          else "given a closing comment."))
        elif channel == "freshdesk":
            sender({**row, "event": "resolved", "ticket_ref": result["ref"]})
            status = notifiers.FRESHDESK_STATUSES.get(notifiers.FRESHDESK_RESOLVED_STATUS, "")
            message = (f"Test ticket {result['number']} created and "
                       + (f"set to {status}." if notifiers.FRESHDESK_RESOLVE else "given a closing note."))
        elif channel == "freshservice":
            sender({**row, "event": "resolved", "ticket_ref": result["ref"]})
            status = notifiers.FRESHSERVICE_STATUSES.get(notifiers.FRESHSERVICE_RESOLVED_STATUS, "")
            message = (f"Test ticket {result['number']} created and "
                       + (f"set to {status}." if notifiers.FRESHSERVICE_RESOLVE else "given a closing note."))
        elif channel == "pagerduty":
            sender({**row, "event": "resolved"})
            message = "Test alert triggered and resolved again."
        elif channel == "snmp":
            n = len(notifiers.SNMP_TRAP_TARGETS)
            message = (f"Test trap sent to {n} receiver{'s' if n != 1 else ''}. Traps get no reply, "
                       "so check that your receiver logged it.")
        elif channel == "email":
            n = len(notifiers.EMAIL_TO)
            if result:
                return False, (f"The mail server took the test for {n - len(result)} of {n} recipients "
                               f"and refused {', '.join(result)}.")
            message = f"Test email sent to {n} recipient{'s' if n != 1 else ''}."
        elif channel.startswith("webhook-"):
            message = "The receiver accepted a test “opened” request."
        else:
            message = "Test sent and accepted."
    except (notifiers.PermanentFailure, notifiers.RetryLater) as exc:
        return False, f"The test failed: {exc}."
    except Exception as exc:  # a bad setting can fail in many ways
        log.warning("Test of %s failed: %r", channel, exc)
        return False, f"The test failed: {type(exc).__name__}."
    elapsed = time.monotonic() - started
    took = f"{elapsed * 1000:.0f} ms" if elapsed < 1 else f"{elapsed:.1f} s"
    return True, f"{message} ({took})"


@bp.post("/settings/channels/<cid>/test")
def channel_test(cid: str):
    _channel_or_404(cid)
    ok, message = run_test(cid)
    flash(message, f"test:{cid}:{'ok' if ok else 'bad'}")
    return redirect(url_for("admin.channels", open=cid) + f"#ch-{cid}")


def _hook_form(form, hook_id: Optional[int], existing: Optional[notifiers.Webhook]):
    data = {"name": form.get("name", "").strip() or "Webhook",
            "url": form.get("url", "").strip(),
            "method": form.get("method", "POST").upper(),
            "events": ",".join(e for e in notifiers.EVENTS if e in form.getlist("events")),
            "template": form.get("template", "").strip(),
            "content_type": form.get("content_type", "").strip() or "application/json",
            "headers": form.get("headers", "").strip(),
            "secret": form.get("secret", "").strip(),
            "remove_headers": bool(form.get("remove_headers")),
            "remove_secret": bool(form.get("remove_secret"))}
    errors = notifiers.stored_secret_errors(
        existing, data["url"], data["headers"], data["secret"],
        data["remove_headers"], data["remove_secret"])
    trial = notifiers.Webhook(
        id=hook_id or 0, name=data["name"], url=data["url"], method=data["method"],
        headers="" if data["remove_headers"] else (data["headers"] or (existing.headers if existing else "")),
        template=data["template"], content_type=data["content_type"],
        secret=data["secret"] or (existing.secret if existing else ""),
        events=settings.split_list(data["events"]))
    return data, errors + notifiers.webhook_errors(trial)


@bp.post("/settings/webhooks/new")
def webhook_new():
    data, errors = _hook_form(request.form, None, None)
    errors += _quiet_error(request.form)
    if errors:
        return channels(submitted={"new": request.form}, open_id="new", errors=errors)
    with db.get_conn() as conn:
        hook_id = settings.webhook_save(conn, None, data, _actor())
        _save_channel_quiet(conn, f"webhook-{hook_id}", data["name"], request.form)
        flash(f"Webhook {data['name']!r} added. The poller uses it {_next_poll(conn)}.", "ok")
    return redirect(url_for("admin.channels", open=f"webhook-{hook_id}") + f"#ch-webhook-{hook_id}")


def _hook_or_404(conn, hook_id: int) -> dict:
    for w in settings.webhooks(conn):
        if w["id"] == hook_id:
            return w
    abort(404)


@bp.post("/settings/webhooks/<int:hook_id>")
def webhook_save(hook_id: int):
    with db.get_conn() as conn:
        w = _hook_or_404(conn, hook_id)
        data, errors = _hook_form(request.form, hook_id, w["hook"])
        errors += _quiet_error(request.form)
        if errors:
            return channels(submitted={f"webhook-{hook_id}": request.form},
                            open_id=f"webhook-{hook_id}", errors=errors)
        settings.webhook_save(conn, hook_id, data, _actor())
        _save_channel_quiet(conn, f"webhook-{hook_id}", data["name"], request.form)
        flash(f"Webhook {data['name']!r} saved. The poller uses it {_next_poll(conn)}.", "ok")
    return redirect(url_for("admin.channels", open=f"webhook-{hook_id}") + f"#ch-webhook-{hook_id}")


@bp.post("/settings/webhooks/<int:hook_id>/toggle")
def webhook_toggle(hook_id: int):
    with db.get_conn() as conn:
        w = _hook_or_404(conn, hook_id)
        settings.webhook_enable(conn, hook_id, not w["enabled"], _actor())
        flash(f"Webhook {w['name']!r} switched {'off' if w['enabled'] else 'on'}.", "ok")
    return redirect(url_for("admin.channels") + f"#ch-webhook-{hook_id}")


@bp.post("/settings/webhooks/<int:hook_id>/delete")
def webhook_delete(hook_id: int):
    with db.get_conn() as conn:
        w = _hook_or_404(conn, hook_id)
        settings.webhook_delete(conn, hook_id, _actor())
        flash(f"Webhook {w['name']!r} deleted. Notices already queued for it won't be sent.", "ok")
    return redirect(url_for("admin.channels"))


@bp.post("/settings/webhooks/<int:hook_id>/test")
def webhook_test(hook_id: int):
    with db.get_conn() as conn:
        _hook_or_404(conn, hook_id)
    channel = f"webhook-{hook_id}"
    ok, message = run_test(channel)
    flash(message, f"test:{channel}:{'ok' if ok else 'bad'}")
    return redirect(url_for("admin.channels", open=channel) + f"#ch-{channel}")


# ─── Settings: API tokens ───────────────────────────────────────────────────

@bp.get("/settings/tokens")
def tokens(new_token: str = "", error: str = "", new_calendar_link: str = ""):
    with db.get_conn() as conn:
        rows = settings.api_tokens(conn)
        people = settings.users(conn)
        calendars = settings.calendar_feeds(conn)
    return render_template("settings_tokens.html", tokens=rows, people=people,
                           scopes=api.SCOPES, defaults=api.DEFAULT_SCOPES,
                           new_token=new_token, error=error,
                           calendars=calendars, calendar_providers=feeds.provider_names(),
                           new_calendar_link=new_calendar_link)


@bp.post("/settings/tokens/new")
def token_new():
    form = request.form
    try:
        user_id = int(form.get("user_id", ""))
    except ValueError:
        return tokens(error="Choose who this token acts as.")
    name = form.get("name", "").strip()
    if not name:
        return tokens(error="Give the token a name so you can recognise it later.")
    with db.get_conn() as conn:
        person = settings.user(conn, user_id)
        if not person:
            return tokens(error="That user no longer exists.")
        scopes = [s for s in api.SCOPES if form.get(s)]
        if person["role"] != "admin":
            scopes = [s for s in scopes if s in api.READ_SCOPES]
        if not scopes:
            scopes = list(api.DEFAULT_SCOPES)
        _, plaintext = settings.create_api_token(conn, user_id, name, scopes, _actor())
    return tokens(new_token=plaintext)


@bp.post("/settings/tokens/<int:token_id>/revoke")
def token_revoke(token_id: int):
    with db.get_conn() as conn:
        name = settings.revoke_api_token(conn, token_id, _actor())
    flash(f"Revoked {name}.", "ok" if name else "bad")
    return redirect(url_for("admin.tokens"))


@bp.post("/settings/tokens/calendar/new")
def calendar_new():
    form = request.form
    name = form.get("name", "").strip()
    if not name:
        return tokens(error="Give the calendar feed a name so you can recognise it later.")
    if form.get("watching") == "choose":
        chosen = [p for p in form.getlist("providers") if p in feeds.provider_names()]
        if not chosen:
            return tokens(error="Choose at least one provider, or use the same providers as your watch list.")
    else:
        chosen = None
    with db.get_conn() as conn:
        _, link = settings.create_calendar_feed(conn, g.user["id"], name, chosen, _actor())
    return tokens(new_calendar_link=url_for("calendar.calendar_feed", name=link + ".ics", _external=True))


@bp.post("/settings/tokens/calendar/<int:feed_id>/revoke")
def calendar_revoke(feed_id: int):
    with db.get_conn() as conn:
        name = settings.revoke_calendar_feed(conn, feed_id, _actor())
    flash(f"Revoked calendar feed {name}. Its link stops working now.", "ok" if name else "bad")
    return redirect(url_for("admin.tokens"))


@bp.post("/settings/tokens/service")
def token_service():
    form = request.form
    name, email = form.get("name", "").strip(), form.get("email", "").strip()
    role = form.get("role", "viewer")
    if not name or "@" not in email or role not in settings.ROLES:
        return tokens(error="Enter a name, an email and a role for the service account.")
    with db.get_conn() as conn:
        try:
            settings.create_user(conn, email, name, role, _actor(), kind="service")
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            return tokens(error=f"There's already an account for {email}.")
    flash(f"Added service account {name}. Create a token for it below.", "ok")
    return redirect(url_for("admin.tokens"))


# ─── Settings: users ────────────────────────────────────────────────────────

def _link(token: str) -> str:
    return request.url_root.rstrip("/") + url_for("admin.welcome", token=token)


@bp.get("/settings/users")
def users(new_link: Optional[dict] = None, error: Optional[str] = None, adding: bool = False,
          form: Optional[dict] = None):
    with db.get_conn() as conn:
        people = settings.users(conn)
        history = settings.history(conn)
    now = datetime.now(timezone.utc)
    for p in people:
        if p["active"]:
            p["last"] = f"{p['last_login']:%d %b %Y %H:%M}" if p["last_login"] else "Never"
        elif p["setup_expires"] and p["setup_expires"] > now:
            hours = max(1, int((p["setup_expires"] - now).total_seconds() // 3600))
            p["last"] = f"Not yet: setup link expires in {hours} h"
        else:
            p["last"] = "Not yet: setup link expired"
    return render_template("settings_users.html", people=people, history=history,
                           new_link=new_link, error=error,
                           adding=adding or request.args.get("add") == "1", form=form or {})


@bp.post("/settings/users/new")
def user_new():
    form = request.form
    name, email, role = form.get("name", "").strip(), form.get("email", "").strip(), form.get("role")
    if not name or "@" not in email or role not in settings.ROLES:
        return users(error="Enter a name, an email and a role.", adding=True, form=form)
    with db.get_conn() as conn:
        try:
            new = settings.create_user(conn, email, name, role, _actor())
        except psycopg2.errors.UniqueViolation:
            conn.rollback()
            return users(error=f"There's already an account for {email}.", adding=True, form=form)
    return users(new_link={"name": name, "role": role, "url": _link(new.token)})


@bp.post("/settings/users/<int:user_id>/role")
def user_role(user_id: int):
    if user_id == g.user["id"]:
        return users(error="You can't change your own role. Ask another admin.")
    with db.get_conn() as conn:
        problem = settings.set_role(conn, user_id, request.form.get("role", ""), _actor())
    if problem:
        return users(error=problem)
    flash("Role changed.", "ok")
    return redirect(url_for("admin.users"))


@bp.post("/settings/users/<int:user_id>/link")
def user_link(user_id: int):
    with db.get_conn() as conn:
        person = settings.user(conn, user_id)
        if not person:
            abort(404)
        new = settings.new_setup_link(conn, user_id, _actor())
    return users(new_link={"name": person["name"], "role": person["role"], "url": _link(new.token)})


@bp.post("/settings/users/<int:user_id>/delete")
def user_delete(user_id: int):
    if user_id == g.user["id"]:
        return users(error="You can't remove your own account.")
    with db.get_conn() as conn:
        problem = settings.delete_user(conn, user_id, _actor())
    if problem:
        return users(error=problem)
    flash("Account removed. They're signed out on their next click.", "ok")
    return redirect(url_for("admin.users"))
