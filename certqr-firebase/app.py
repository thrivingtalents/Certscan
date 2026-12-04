"""CertQR - QR-based certificate registration.

Run locally:   python app.py        (then open http://localhost:5000/admin)
Production:    gunicorn -w 2 -b 0.0.0.0:8000 "app:create_app()"
"""
import csv
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from datetime import datetime
from email.utils import parseaddr
from functools import wraps
from zoneinfo import ZoneInfo
from pathlib import Path

from PIL import Image
from flask import (Flask, Response, abort, flash, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

import bulk
import mailer
import render
from config import Config
from db import get_db, init_db, now_iso

# Windows can map .js/.css to text/plain in the registry; with nosniff the browser then refuses them
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("font/woff2", ".woff2")

CODE_ALPHABET ="ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}$")
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,58})[a-z0-9]$")
SLUG_RULE = "Use 3-60 lowercase letters, numbers and dashes."
SLUG_TAKEN = "Another session already uses this link."
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


# ======================================================================== helpers

class RateLimiter:
    """Small in-memory sliding-window limiter (per process)."""

    def __init__(self):
        self.hits = defaultdict(deque)

    def allow(self, key, limit, window=60):
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


limiter = RateLimiter()


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s[:50].strip("-") or "session")


def unique_slug(db, base, exclude_id=None):
    slug, n = base, 2
    while True:
        row = db.execute("SELECT id FROM events WHERE slug=?", (slug,)).fetchone()
        if row is None or row["id"] == exclude_id:
            return slug
        slug = f"{base}-{n}"
        n += 1


def new_code(db):
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        if not db.execute("SELECT 1 FROM participants WHERE cert_code=?", (code,)).fetchone():
            return code


def clean_name(raw):
    name = re.sub(r"\s+", " ", (raw or "")).strip()
    name = "".join(ch for ch in name if ch.isprintable() and ch not in "<>{}[]\\|^~`")
    return name


def fnum(value, default, lo, hi):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def event_by_id(event_id):
    ev = get_db().execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if ev is None:
        abort(404)
    return ev


def event_by_slug(slug):
    ev = get_db().execute("SELECT * FROM events WHERE slug=?", (slug,)).fetchone()
    if ev is None:
        abort(404)
    return ev


DONE_DEFAULTS = {"done_heading": "You're all set", "done_title": "Certificate ready, {first_name}!",
                 "done_message": ""}
DONE_PLACEHOLDERS = ("{name}", "{first_name}", "{session}", "{client}", "{date}")
# email_status values, with the label the admin panel shows
EMAIL_STATUSES = {"sent": "Sent", "queued": "Queued", "sending": "Sending", "failed": "Failed", "none": "Not emailed"}
# ready-made thank-you texts the admin can start from
DONE_SAMPLES = [
    {"label": "Workshop", "heading": "Thank you for joining us!", "title": "Well done, {first_name}!",
     "message": "Thank you for taking part in {session}. We hope you enjoyed the workshop and picked up "
                "something useful to take back to work.\n\nYour certificate is on its way to your inbox. "
                "We'd love to see you at our next session!"},
    {"label": "Training programme", "heading": "Congratulations!", "title": "You did it, {first_name}!",
     "message": "Congratulations on completing {session}. Your certificate of completion is ready below and "
                "has also been sent to your email.\n\nKeep learning and keep thriving!"},
    {"label": "Webinar / talk", "heading": "Thanks for attending", "title": "Your certificate is ready, {first_name}",
     "message": "Thank you for attending {session}. Your E-Certificate has been sent to your email, and you "
                "can download it below at any time."},
    {"label": "For a client", "heading": "Thank you!", "title": "Certificate ready, {first_name}!",
     "message": "Thank you for being part of {session}, organised by Thriving Talents for {client}. "
                "Your certificate has been emailed to you. Have a great day ahead!"},
]
DONE_FIELDS = ("done_heading", "done_title", "done_message", "done_button_label", "done_button_url",
               "done_show_download", "done_show_view")


def done_texts(ev, full_name):
    """The thank-you page's heading, title and message for one participant, placeholders filled in."""
    values = {"name": full_name, "first_name": full_name.split(" ")[0], "session": ev["name"],
              "client": ev["client_name"] or "", "date": ev["event_date"] or ""}
    return {key[5:]: mailer.fill(ev[key] or default, values) for key, default in DONE_DEFAULTS.items()}


def safe_filename(full_name):
    return "".join(ch if ch.isalnum() else "_" for ch in full_name).strip("_")[:60] or "Certificate"


def thumb_of(preview_file):
    """File name of the small thumbnail made from a design preview (event-1-ab12-preview.png -> ...-thumb.jpg)."""
    return preview_file.rsplit("-preview", 1)[0] + "-thumb.jpg" if preview_file else None


def paths(app):
    d = Path(app.config["DATA_DIR"])
    return d / "templates", d / "certs"


# ======================================================================== app factory

def check_production_settings():
    """On Render or Cloud Run, refuse to start with settings that are unsafe or break logins."""
    if not (os.environ.get("RENDER") or os.environ.get("K_SERVICE")):
        return
    missing = []
    if not os.environ.get("SECRET_KEY"):
        # each gunicorn worker would invent its own key, so logins and forms fail at random
        missing.append("SECRET_KEY (a long random string)")
    if os.environ.get("ADMIN_PASSWORD", "change-me") == "change-me":
        missing.append("ADMIN_PASSWORD (your admin login password)")
    if missing:
        raise RuntimeError("Set these in the hosting environment, then redeploy: " + "; ".join(missing))


def create_app(overrides=None):
    check_production_settings()
    app = Flask(__name__)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)
    data = Path(app.config["DATA_DIR"])
    for sub in ("templates", "certs", "outbox", "fonts"):
        (data / sub).mkdir(parents=True, exist_ok=True)
    init_db(app)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    tpl_dir, cert_dir = paths(app)

    worker = None
    if app.config["RUN_MAIL_WORKER"]:
        worker = mailer.MailWorker(app)
        worker.start()
    app.extensions["mail_worker"] = worker

    def wake_mailer():
        if app.extensions.get("mail_worker"):
            app.extensions["mail_worker"].wake()

    # ---------------------------------------------------------------- security

    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(24)
        return session["_csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token
    app.jinja_env.globals["app_name"] = app.config["APP_NAME"]
    app.jinja_env.globals["base_url"] = app.config["BASE_URL"]

    asset_versions = {}

    def asset(filename):
        """Address of a file in static/ with a stamp of its contents. Browsers may keep a copy of a static file
        for 5 minutes, so without the stamp a new look or script only showed up that long after a deploy."""
        if filename not in asset_versions:
            try:
                data_ = (Path(app.static_folder) / filename).read_bytes()
                asset_versions[filename] = hashlib.sha1(data_).hexdigest()[:10]
            except OSError:
                asset_versions[filename] = ""
        v = asset_versions[filename]
        return url_for("static", filename=filename, v=v) if v else url_for("static", filename=filename)

    app.jinja_env.globals["asset"] = asset
    render.UPLOAD_FONT_DIR = data / "fonts"
    font_dir = data / "fonts"

    def font_choices():
        """Fonts for the design editor, grouped: [(group, [(key, label, css family)])]."""
        groups = {}
        for key, f in render.FONTS.items():
            groups.setdefault(f[3], []).append((key, f[0], f[2]))
        uploaded = [(r["key"], r["name"], f"CQ {r['key']}") for r in
                    get_db().execute("SELECT key, name FROM fonts ORDER BY name")]
        if uploaded:
            groups["Uploaded"] = uploaded
        return list(groups.items())
    try:
        tz = ZoneInfo(app.config["DISPLAY_TZ"])
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("UTC")

    def localtime(iso, fmt="%d %b %Y, %H:%M"):
        if not iso:
            return ""
        try:
            return datetime.fromisoformat(iso).astimezone(tz).strftime(fmt)
        except ValueError:
            return iso

    app.jinja_env.filters["localtime"] = localtime

    @app.before_request
    def check_csrf():
        if request.method == "POST":
            sent = request.form.get("csrf_token", "")
            if not sent or not hmac.compare_digest(sent, session.get("_csrf", "")):
                abort(400, "Your form expired. Go back, refresh the page and try again.")

    # Static files (styles, scripts, fonts, logo) get ?v=<content hash> in their address, so browsers can keep
    # them for a year and still fetch the new copy the moment a file changes.
    static_versions = {}

    def static_version(filename):
        if filename not in static_versions:
            try:
                data = (Path(app.static_folder) / filename).read_bytes()
                static_versions[filename] = hashlib.md5(data, usedforsecurity=False).hexdigest()[:10]
            except OSError:
                static_versions[filename] = ""
        return static_versions[filename]

    @app.url_defaults
    def add_static_version(endpoint, values):
        if endpoint == "static" and "filename" in values and "v" not in values:
            v = static_version(values["filename"])
            if v:
                values["v"] = v

    @app.after_request
    def headers(resp):
        if request.endpoint == "static" and resp.status_code in (200, 304):
            # versioned files never change; unversioned ones (fonts named inside app.css) rarely do
            resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if request.args.get("v")
                                             else "public, max-age=604800")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp

    def admin_required(view):
        @wraps(view)
        def wrapped(*a, **kw):
            if not session.get("admin"):
                return redirect(url_for("admin_login", next=request.path))
            return view(*a, **kw)
        return wrapped

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(429)
    def http_error(err):
        msgs = {404: "We couldn't find that page.", 413: "That file is too large.",
                429: "Too many attempts. Please wait a minute and try again."}
        message = msgs.get(err.code) or getattr(err, "description", "Something went wrong.")
        return render_template("public/message.html", title="Oops", message=message), err.code

    # ================================================================ public

    @app.get("/")
    def home():
        # participants arrive through their session's QR link, so the bare address is for organisers
        return redirect(url_for("admin_home"))

    @app.route("/r/<slug>", methods=["GET", "POST"])
    def register(slug):
        ev = event_by_slug(slug)
        if ev["status"] != "open" or not ev["template_file"]:
            return render_template("public/closed.html", ev=ev)
        pending = session.get("pending", {})
        form = {"full_name": pending.get("full_name", "") if pending.get("slug") == slug else "",
                "email": pending.get("email", "") if pending.get("slug") == slug else "",
                "access_code": ""}
        errors = {}
        if request.method == "POST":
            if not limiter.allow(("reg", client_ip()), app.config["REGISTER_LIMIT_PER_MIN"]):
                abort(429)
            form["full_name"] = clean_name(request.form.get("full_name"))
            form["email"] = (request.form.get("email") or "").strip().lower()
            form["access_code"] = (request.form.get("access_code") or "").strip()
            if len(form["full_name"]) < 2 or not re.search(r"[^\W\d_]", form["full_name"]):
                errors["full_name"] = "Enter your full name."
            elif len(form["full_name"]) > 80:
                errors["full_name"] = "That name is too long (80 characters max)."
            if not EMAIL_RE.match(form["email"]) or len(form["email"]) > 254:
                errors["email"] = "Enter a valid email address."
            if ev["access_code"] and form["access_code"].lower() != ev["access_code"].lower():
                errors["access_code"] = "That attendance code isn't right. Ask the organiser."
            if not errors:
                session["pending"] = {"slug": slug, "full_name": form["full_name"], "email": form["email"],
                                      "ok": True}
                return redirect(url_for("confirm", slug=slug))
        return render_template("public/register.html", ev=ev, form=form, errors=errors)

    def pending_for(slug):
        p = session.get("pending")
        if not p or p.get("slug") != slug or not p.get("ok"):
            return None
        return p

    @app.get("/r/<slug>/preview.jpg")
    def public_preview(slug):
        ev = event_by_slug(slug)
        p = pending_for(slug)
        if p is None or not ev["template_file"]:
            abort(404)
        if not limiter.allow(("prev", client_ip()), 30):
            abort(429)
        pdf = render.render_certificate(ev, p["full_name"], tpl_dir)
        return Response(render.pdf_to_jpeg(pdf, width=1000), mimetype="image/jpeg",
                        headers={"Cache-Control": "no-store"})

    @app.route("/r/<slug>/confirm", methods=["GET", "POST"])
    def confirm(slug):
        ev = event_by_slug(slug)
        if ev["status"] != "open" or not ev["template_file"]:
            return render_template("public/closed.html", ev=ev)
        p = pending_for(slug)
        if p is None:
            return redirect(url_for("register", slug=slug))
        if request.method == "GET":
            return render_template("public/confirm.html", ev=ev, p=p, t=int(time.time()))

        if not limiter.allow(("confirm", client_ip()), app.config["REGISTER_LIMIT_PER_MIN"]):
            abort(429)
        db = get_db()
        session.pop("pending", None)
        # every submission gets its own certificate, even when the email has been used before
        full_name = render.format_name(p["full_name"], ev["name_case"])
        code = new_code(db)
        token = secrets.token_urlsafe(18)
        pdf = render.render_certificate(ev, full_name, tpl_dir)
        pdf_name = f"{ev['id']}-{code}.pdf"
        (cert_dir / pdf_name).write_bytes(pdf)
        db.execute(
            "INSERT INTO participants (event_id, full_name, email, cert_code, token, pdf_file, ip, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (ev["id"], full_name, p["email"], code, token, pdf_name, client_ip(), now_iso()))
        db.commit()
        wake_mailer()
        return redirect(url_for("done", slug=slug, code=code, token=token))

    @app.get("/r/<slug>/done/<code>/<token>")
    def done(slug, code, token):
        ev = event_by_slug(slug)
        p = get_db().execute("SELECT * FROM participants WHERE cert_code=? AND event_id=?", (code, ev["id"])).fetchone()
        if p is None or not hmac.compare_digest(p["token"], token):
            abort(404)
        return render_template("public/done.html", ev=ev, p=p, texts=done_texts(ev, p["full_name"]))

    @app.get("/r/<slug>/status/<code>/<token>")
    def mail_status(slug, code, token):
        p = get_db().execute("SELECT * FROM participants WHERE cert_code=?", (code,)).fetchone()
        if p is None or not hmac.compare_digest(p["token"], token):
            abort(404)
        return jsonify(status=p["email_status"])

    @app.post("/r/<slug>/resend/<code>/<token>")
    def public_resend(slug, code, token):
        db = get_db()
        p = db.execute("SELECT * FROM participants WHERE cert_code=?", (code,)).fetchone()
        if p is None or not hmac.compare_digest(p["token"], token):
            abort(404)
        if p["email_status"] in ("queued", "sending"):
            flash("It's on its way. Give it a minute, and check your spam folder.", "ok")
        else:
            db.execute("UPDATE participants SET email_status='queued', email_attempts=0, next_attempt_at=NULL "
                       "WHERE id=?", (p["id"],))
            db.commit()
            wake_mailer()
            flash("Sending it again now.", "ok")
        return redirect(url_for("done", slug=slug, code=code, token=token))

    @app.get("/c/<code>/<token>")
    def download(code, token):
        p = get_db().execute("SELECT * FROM participants WHERE cert_code=?", (code,)).fetchone()
        if p is None or not hmac.compare_digest(p["token"], token):
            abort(404)
        return send_file(pdf_path(p), mimetype="application/pdf", as_attachment=request.args.get("dl") == "1",
                         download_name=f"Certificate_{safe_filename(p['full_name'])}.pdf")

    def pdf_path(p, ev=None):
        """Path of a participant's certificate in the session's current design.

        Makes it now if the background worker hasn't yet, or if it was made before the design last changed
        (otherwise a download could show the name where the box used to be).
        """
        if p["pdf_file"]:
            ev = ev or get_db().execute("SELECT * FROM events WHERE id=?", (p["event_id"],)).fetchone()
            if not mailer.is_outdated(cert_dir / p["pdf_file"], ev):
                return cert_dir / p["pdf_file"]
        return cert_dir / mailer.make_pdf(get_db(), p["id"], tpl_dir, cert_dir)

    def remake_certificates(db, event_id):
        """After a design change, have the worker re-make the session's certificates in the new design, so
        single downloads and bulk exports all show every name where the name box is now. Returns how many."""
        return db.execute("UPDATE participants SET pdf_file=NULL, pdf_claimed_at=NULL "
                          "WHERE event_id=? AND pdf_file IS NOT NULL", (event_id,)).rowcount

    @app.route("/healthz")
    def healthz():
        get_db().execute("SELECT 1")
        return "ok"

    # ================================================================ admin: auth

    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        error = None
        if request.method == "POST":
            if not limiter.allow(("login", client_ip()), 8, window=300):
                abort(429)
            if hmac.compare_digest(request.form.get("password", ""), app.config["ADMIN_PASSWORD"]):
                session.clear()
                session["admin"] = True
                session.permanent = True
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/admin") else url_for("admin_home"))
            error = "Wrong password."
        return render_template("admin/login.html", error=error,
                               default_pw=app.config["ADMIN_PASSWORD"] == "change-me")

    @app.post("/admin/logout")
    def admin_logout():
        session.clear()
        return redirect(url_for("admin_login"))

    # ================================================================ admin: sessions

    @app.get("/admin")
    @admin_required
    def admin_home():
        db = get_db()
        q = (request.args.get("q") or "").strip()[:100]
        rows = db.execute(
            "SELECT e.*, "
            " (SELECT COUNT(*) FROM participants p WHERE p.event_id=e.id) AS n_total,"
            " (SELECT COUNT(*) FROM participants p WHERE p.event_id=e.id AND p.email_status='sent') AS n_sent,"
            " (SELECT COUNT(*) FROM participants p WHERE p.event_id=e.id AND p.email_status='failed') AS n_failed "
            "FROM events e ORDER BY e.id DESC").fetchall()
        total_sent = sum(r["n_sent"] for r in rows)
        found = None
        if q:
            # search certificates by the participant's name or email, and sessions by session or client name
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            found = db.execute(
                "SELECT p.*, e.name AS session_name, e.client_name FROM participants p JOIN events e ON e.id=p.event_id "
                "WHERE p.full_name LIKE ? ESCAPE '\\' OR p.email LIKE ? ESCAPE '\\' "
                "OR e.client_name LIKE ? ESCAPE '\\' OR e.name LIKE ? ESCAPE '\\' "
                "ORDER BY p.id DESC LIMIT 200", (like,) * 4).fetchall()
            hit_events = {p["event_id"] for p in found}
            ql = q.lower()
            rows = [e for e in rows if ql in e["name"].lower() or ql in (e["client_name"] or "").lower()
                    or e["id"] in hit_events]
        return render_template("admin/sessions.html", events=rows, total_sent=total_sent, q=q, found=found,
                               statuses=EMAIL_STATUSES,
                               smtp=bool(mailer.mail_settings(db, app.config)["SMTP_HOST"]))

    def save_template_upload(ev_id, file):
        data = file.read()
        info = render.process_template(data, file.filename, tpl_dir, f"event-{ev_id}-{secrets.token_hex(4)}")
        return info

    def session_form(ev=None):
        db = get_db()
        form = dict(ev) if ev else {"name": "", "client_name": "", "event_date": "", "slug": "", "access_code": "",
                                    "status": "open",
                                    "email_subject": mailer.DEFAULT_SUBJECT, "email_body": mailer.DEFAULT_BODY,
                                    "done_heading": "", "done_title": "", "done_message": "",
                                    "done_button_label": "", "done_button_url": "",
                                    "done_show_download": 1, "done_show_view": 1}
        errors = {}
        if request.method == "POST":
            form["done_heading"] = (request.form.get("done_heading") or "").strip()[:120]
            form["done_title"] = (request.form.get("done_title") or "").strip()[:160]
            form["done_message"] = (request.form.get("done_message") or "").replace("\r\n", "\n").strip()[:3000]
            form["done_button_label"] = (request.form.get("done_button_label") or "").strip()[:60]
            form["done_button_url"] = (request.form.get("done_button_url") or "").strip()[:500]
            form["done_show_download"] = 1 if request.form.get("done_show_download") else 0
            form["done_show_view"] = 1 if request.form.get("done_show_view") else 0
            if form["done_button_url"] and not re.match(r"^https?://\S+$", form["done_button_url"]):
                errors["done_button_url"] = "Use a full web address starting with https://"
            if bool(form["done_button_label"]) != bool(form["done_button_url"]):
                errors["done_button_url"] = "Fill in both the button text and its link, or leave both empty."
            form["name"] = (request.form.get("name") or "").strip()[:120]
            form["client_name"] = (request.form.get("client_name") or "").strip()[:120]
            form["event_date"] = (request.form.get("event_date") or "").strip()[:40]
            form["slug"] = (request.form.get("slug") or "").strip().lower()
            form["access_code"] = (request.form.get("access_code") or "").strip()[:40]
            form["status"] = "closed" if request.form.get("status") == "closed" else "open"
            form["email_subject"] = (request.form.get("email_subject") or mailer.DEFAULT_SUBJECT).strip()[:200]
            form["email_body"] = (request.form.get("email_body") or mailer.DEFAULT_BODY).replace("\r\n", "\n")[:5000]
            if not form["name"]:
                errors["name"] = "Give the session a name."
            if not form["client_name"]:
                errors["client_name"] = "Enter the client name."
            if not form["slug"]:
                form["slug"] = unique_slug(db, slugify(form["name"]), ev["id"] if ev else None)
            elif not SLUG_RE.match(form["slug"]):
                errors["slug"] = SLUG_RULE
            else:
                taken = db.execute("SELECT id FROM events WHERE slug=?", (form["slug"],)).fetchone()
                if taken and (not ev or taken["id"] != ev["id"]):
                    errors["slug"] = SLUG_TAKEN
            upload = request.files.get("template")
            has_upload = upload is not None and upload.filename
            if not ev and not has_upload:
                errors["template"] = "Upload the certificate design (PNG, JPG or PDF)."
            if not errors:
                if ev is None:
                    cur = db.execute(
                        "INSERT INTO events (slug, name, client_name, event_date, status, access_code, email_subject, "
                        "email_body, name_font, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (form["slug"], form["name"], form["client_name"] or None, form["event_date"], form["status"],
                         form["access_code"] or None, form["email_subject"], form["email_body"], render.DEFAULT_FONT,
                         now_iso()))
                    ev_id = cur.lastrowid
                else:
                    ev_id = ev["id"]
                    db.execute("UPDATE events SET slug=?, name=?, client_name=?, event_date=?, status=?, access_code=?, "
                               "email_subject=?, email_body=? WHERE id=?",
                               (form["slug"], form["name"], form["client_name"] or None, form["event_date"],
                                form["status"], form["access_code"] or None, form["email_subject"], form["email_body"],
                                ev_id))
                db.execute("UPDATE events SET " + ", ".join(f"{k}=?" for k in DONE_FIELDS) + " WHERE id=?",
                           [form[k] for k in DONE_FIELDS] + [ev_id])
                if has_upload:
                    try:
                        info = save_template_upload(ev_id, upload)
                    except render.TemplateError as exc:
                        db.rollback()
                        errors["template"] = str(exc)
                        return render_template("admin/session_form.html", ev=ev, form=form, errors=errors,
                                   done_samples=DONE_SAMPLES)
                    old = [ev["template_file"], ev["preview_file"], thumb_of(ev["preview_file"])] if ev else []
                    db.execute("UPDATE events SET template_file=?, template_kind=?, page_w=?, page_h=?, preview_file=?, "
                               "design_updated_at=? WHERE id=?", (info["template_file"], info["template_kind"],
                                                                  info["page_w"], info["page_h"], info["preview_file"],
                                                                  now_iso(), ev_id))
                    for f in old:
                        if f:
                            (tpl_dir / f).unlink(missing_ok=True)
                    if ev is not None:
                        remake_certificates(db, ev_id)
                db.commit()
                if has_upload:
                    wake_mailer()
                if ev is None or has_upload:
                    flash("Template uploaded. Now drag the name box to where the name should appear.", "ok")
                    return redirect(url_for("admin_design", event_id=ev_id))
                flash("Session saved.", "ok")
                return redirect(url_for("admin_participants", event_id=ev_id))
        return render_template("admin/session_form.html", ev=ev, form=form, errors=errors,
                                   done_samples=DONE_SAMPLES)

    @app.route("/admin/sessions/new", methods=["GET", "POST"])
    @admin_required
    def admin_new():
        return session_form(None)

    @app.route("/admin/sessions/<int:event_id>/edit", methods=["GET", "POST"])
    @admin_required
    def admin_edit(event_id):
        return session_form(event_by_id(event_id))

    def layout_from_form(f):
        """The name layout posted by the design editor, checked and with safe defaults."""
        return {
            "name_x": fnum(f.get("name_x"), .5, 0, 1), "name_y": fnum(f.get("name_y"), .5, 0, 1),
            "name_w": fnum(f.get("name_w"), .6, .05, 1), "name_size": fnum(f.get("name_size"), .07, .01, .3),
            "name_font": f.get("name_font") if render.font_path(f.get("name_font")) else render.DEFAULT_FONT,
            "name_color": f.get("name_color") if HEX_RE.match(f.get("name_color", "")) else "#1E2A4A",
            "name_align": f.get("name_align") if f.get("name_align") in ("left", "center", "right") else "center",
            "name_case": f.get("name_case") if f.get("name_case") in ("as_typed", "upper", "title") else "as_typed",
        }

    def design_page(ev, **extra):
        return render_template("admin/design.html", ev=ev, font_choices=font_choices(),
                               default_font=render.DEFAULT_FONT, default_label=render.FONTS[render.DEFAULT_FONT][0],
                               **extra)

    @app.route("/admin/sessions/<int:event_id>/design", methods=["GET", "POST"])
    @admin_required
    def admin_design(event_id):
        ev = event_by_id(event_id)
        if not ev["template_file"]:
            flash("Upload a certificate design first.", "warn")
            return redirect(url_for("admin_edit", event_id=event_id))
        if request.method == "POST":
            f = request.form
            lay = layout_from_form(f)
            get_db().execute(
                f"UPDATE events SET {', '.join(k + '=?' for k in render.LAYOUT_KEYS)}, design_updated_at=? WHERE id=?",
                [lay[k] for k in render.LAYOUT_KEYS] + [now_iso(), event_id])
            remade = remake_certificates(get_db(), event_id)
            get_db().commit()
            wake_mailer()
            flash("Name position saved." + (f" Updating {remade} existing certificate{'s' if remade != 1 else ''} "
                                            "to match." if remade else ""), "ok")
            if f.get("then") == "qr":
                return redirect(url_for("admin_qr", event_id=event_id))
            return redirect(url_for("admin_design", event_id=event_id))
        custom = get_db().execute("SELECT COUNT(*) FROM participants WHERE event_id=? AND name_layout IS NOT NULL",
                                  (event_id,)).fetchone()[0]
        return design_page(ev, custom_count=custom)

    @app.route("/admin/participants/<int:pid>/design", methods=["GET", "POST"])
    @admin_required
    def admin_person_design(pid):
        """One participant's own name position and style, for a certificate that needs its own arrangement.
        Everyone else keeps following the session's design."""
        p = participant_or_404(pid)
        ev = event_by_id(p["event_id"])
        if not ev["template_file"]:
            flash("Upload a certificate design first.", "warn")
            return redirect(url_for("admin_edit", event_id=ev["id"]))
        if request.method == "POST":
            f = request.form
            reset = f.get("action") == "reset"
            layout = None if reset else json.dumps(layout_from_form(f))
            db = get_db()
            pdf_name = p["pdf_file"] or f"{ev['id']}-{p['cert_code']}.pdf"
            (cert_dir / pdf_name).write_bytes(render.render_certificate(ev, p["full_name"], tpl_dir, layout))
            resend = bool(p["email"]) and f.get("resend") == "1"
            db.execute("UPDATE participants SET name_layout=?, pdf_file=?, pdf_claimed_at=NULL WHERE id=?",
                       (layout, pdf_name, pid))
            if resend:
                db.execute("UPDATE participants SET email_status='queued', email_attempts=0, next_attempt_at=NULL, "
                           "email_error=NULL WHERE id=?", (pid,))
            db.commit()
            if resend:
                wake_mailer()
            what = (f"{p['full_name']}'s certificate follows the session design again." if reset
                    else f"Saved {p['full_name']}'s own name layout.")
            flash(what + (f" Emailing it to {p['email']}." if resend else ""), "ok")
            if reset:
                return redirect(url_for("admin_participants", event_id=ev["id"]))
            return redirect(url_for("admin_person_design", pid=pid))
        return design_page(render.with_layout(ev, p["name_layout"]), person=p)

    @app.get("/admin/sessions/<int:event_id>/template.png")
    @admin_required
    def admin_template_png(event_id):
        ev = event_by_id(event_id)
        if not ev["preview_file"]:
            abort(404)
        resp = send_file(tpl_dir / ev["preview_file"], mimetype="image/png", max_age=3600)
        resp.cache_control.public = False
        resp.cache_control.private = True  # admin-only: browsers may keep it, shared caches may not
        return resp

    @app.get("/admin/sessions/<int:event_id>/thumb.jpg")
    @admin_required
    def admin_template_thumb(event_id):
        """A small copy of the design for the session cards, made the first time it's asked for."""
        ev = event_by_id(event_id)
        if not ev["preview_file"]:
            abort(404)
        thumb = tpl_dir / thumb_of(ev["preview_file"])
        if not thumb.exists():
            img = Image.open(tpl_dir / ev["preview_file"]).convert("RGB")
            img.thumbnail((560, 560), Image.LANCZOS)  # cards show it about 280 px wide; twice that stays sharp
            tmp = thumb.with_name(thumb.name + f".{secrets.token_hex(3)}.tmp")
            img.save(tmp, "JPEG", quality=82, optimize=True, progressive=True)
            tmp.replace(thumb)  # two requests at once never see a half-written file
        # the address changes whenever the design does (?v=), so the browser can keep it
        resp = send_file(thumb, mimetype="image/jpeg", max_age=31536000 if request.args.get("v") else 3600)
        resp.cache_control.public = False
        resp.cache_control.private = True
        return resp

    @app.get("/admin/sessions/<int:event_id>/sample.pdf")
    @admin_required
    def admin_sample(event_id):
        ev = dict(event_by_id(event_id))
        a = request.args
        if a:  # unsaved editor values, so admins can test before saving
            ev.update(name_x=fnum(a.get("name_x"), ev["name_x"], 0, 1), name_y=fnum(a.get("name_y"), ev["name_y"], 0, 1),
                      name_w=fnum(a.get("name_w"), ev["name_w"], .05, 1),
                      name_size=fnum(a.get("name_size"), ev["name_size"], .01, .3),
                      name_font=a.get("name_font") if render.font_path(a.get("name_font")) else ev["name_font"],
                      name_color=a.get("name_color") if HEX_RE.match(a.get("name_color", "")) else ev["name_color"],
                      name_align=a.get("name_align", ev["name_align"]), name_case=a.get("name_case", ev["name_case"]))
        name = clean_name(a.get("sample")) or "Nur Aisyah binti Rahman"
        pdf = render.render_certificate(ev, name, tpl_dir)
        return Response(pdf, mimetype="application/pdf", headers={"Cache-Control": "no-store"})

    @app.route("/admin/sessions/<int:event_id>/qr", methods=["GET", "POST"])
    @admin_required
    def admin_qr(event_id):
        ev = event_by_id(event_id)
        db = get_db()
        slug_error, slug_value = None, ev["slug"]
        if request.form.get("action") == "layout":
            layout = "landscape" if request.form.get("qr_layout") == "landscape" else "portrait"
            db.execute("UPDATE events SET qr_layout=? WHERE id=?", (layout, event_id))
            db.commit()
            return redirect(url_for("admin_qr", event_id=event_id))
        if request.form.get("action") == "slug":
            # the part of the link after /r/; the QR code changes with it
            slug_value = (request.form.get("slug") or "").strip().lower()
            slug_value = re.sub(r"[\s_]+", "-", slug_value)
            taken = db.execute("SELECT id FROM events WHERE slug=?", (slug_value,)).fetchone()
            if not SLUG_RE.match(slug_value):
                slug_error = SLUG_RULE
            elif taken and taken["id"] != event_id:
                slug_error = SLUG_TAKEN
            else:
                if slug_value != ev["slug"]:
                    db.execute("UPDATE events SET slug=? WHERE id=?", (slug_value, event_id))
                    db.commit()
                    flash("Link changed. The QR code below is the new one; codes printed before no longer work.", "ok")
                return redirect(url_for("admin_qr", event_id=event_id))
        link = f"{app.config['BASE_URL']}/r/{ev['slug']}"
        return render_template("admin/qr.html", ev=ev, link=link, qr_svg=render.qr_svg(link),
                               slug_error=slug_error, slug_value=slug_value)

    @app.get("/admin/sessions/<int:event_id>/qr.<fmt>")
    @admin_required
    def admin_qr_file(event_id, fmt):
        ev = event_by_id(event_id)
        link = f"{app.config['BASE_URL']}/r/{ev['slug']}"
        if fmt == "png":
            data, mime = render.qr_png(link, box=24), "image/png"
        elif fmt == "pdf":
            data, mime = render.qr_poster_pdf(ev, link), "application/pdf"
        elif fmt == "pptx":
            data = render.qr_slide_pptx(ev, link)
            mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        else:
            abort(404)
        name = {"png": "qr", "pdf": "qr-poster", "pptx": "qr-slide"}[fmt]
        return Response(data, mimetype=mime,
                        headers={"Content-Disposition": f'attachment; filename="{name}-{ev["slug"]}.{fmt}"'})

    @app.post("/admin/sessions/<int:event_id>/toggle")
    @admin_required
    def admin_toggle(event_id):
        ev = event_by_id(event_id)
        new = "closed" if ev["status"] == "open" else "open"
        get_db().execute("UPDATE events SET status=? WHERE id=?", (new, event_id))
        get_db().commit()
        flash(f"{ev['name']} is now {'closed' if new == 'closed' else 'open'}.", "ok")
        return redirect(request.form.get("back") or url_for("admin_home"))

    @app.post("/admin/sessions/<int:event_id>/duplicate")
    @admin_required
    def admin_duplicate(event_id):
        ev = event_by_id(event_id)
        db = get_db()
        name = f"{ev['name']} (copy)"
        slug = unique_slug(db, slugify(name))
        copied = ("name_x", "name_y", "name_w", "name_size", "name_font", "name_color", "name_align", "name_case",
                  "email_subject", "email_body", "client_name", "qr_layout") + DONE_FIELDS
        cur = db.execute(
            f"INSERT INTO events (slug, name, event_date, status, access_code, created_at, {', '.join(copied)}) "
            f"VALUES ({', '.join('?' * (6 + len(copied)))})",
            [slug, name, "", "closed", None, now_iso()] + [ev[k] for k in copied])
        new_id = cur.lastrowid
        if ev["template_file"]:
            stem = f"event-{new_id}-{secrets.token_hex(4)}"
            ext = Path(ev["template_file"]).suffix
            shutil.copy(tpl_dir / ev["template_file"], tpl_dir / f"{stem}{ext}")
            shutil.copy(tpl_dir / ev["preview_file"], tpl_dir / f"{stem}-preview.png")
            db.execute("UPDATE events SET template_file=?, template_kind=?, page_w=?, page_h=?, preview_file=? WHERE id=?",
                       (f"{stem}{ext}", ev["template_kind"], ev["page_w"], ev["page_h"], f"{stem}-preview.png", new_id))
        db.commit()
        flash("Session duplicated with the same design. Rename it and open the session when ready.", "ok")
        return redirect(url_for("admin_edit", event_id=new_id))

    @app.post("/admin/sessions/<int:event_id>/delete")
    @admin_required
    def admin_delete(event_id):
        ev = event_by_id(event_id)  # the sessions page asks the admin to confirm before posting here
        db = get_db()
        for p in db.execute("SELECT pdf_file FROM participants WHERE event_id=?", (event_id,)):
            if p["pdf_file"]:
                (cert_dir / p["pdf_file"]).unlink(missing_ok=True)
        for f in (ev["template_file"], ev["preview_file"], thumb_of(ev["preview_file"])):
            if f:
                (tpl_dir / f).unlink(missing_ok=True)
        db.execute("DELETE FROM participants WHERE event_id=?", (event_id,))
        db.execute("DELETE FROM events WHERE id=?", (event_id,))
        db.commit()
        flash(f"Deleted {ev['name']} and its certificates.", "ok")
        return redirect(url_for("admin_home"))

    # ================================================================ admin: participants

    @app.get("/admin/sessions/<int:event_id>/participants")
    @admin_required
    def admin_participants(event_id):
        ev = event_by_id(event_id)
        q = (request.args.get("q") or "").strip()
        status = request.args.get("status", "")
        sql = "SELECT * FROM participants WHERE event_id=?"
        args = [event_id]
        if q:
            sql += " AND (full_name LIKE ? OR email LIKE ?)"
            args += [f"%{q}%"] * 2
        if status in EMAIL_STATUSES:
            sql += " AND email_status=?"
            args.append(status)
        rows = get_db().execute(sql + " ORDER BY id DESC LIMIT 2000", args).fetchall()
        counts = {r["email_status"]: r["n"] for r in get_db().execute(
            "SELECT email_status, COUNT(*) n FROM participants WHERE event_id=? GROUP BY email_status", (event_id,))}
        making = get_db().execute("SELECT COUNT(*) FROM participants WHERE event_id=? AND pdf_file IS NULL",
                                  (event_id,)).fetchone()[0]
        unsent = get_db().execute("SELECT COUNT(*) FROM participants WHERE event_id=? AND email IS NOT NULL "
                                  "AND email_status='none'", (event_id,)).fetchone()[0]
        return render_template("admin/participants.html", ev=ev, rows=rows, q=q, status=status, counts=counts,
                               total=sum(counts.values()), making=making, unsent=unsent, statuses=EMAIL_STATUSES)

    @app.get("/admin/sessions/<int:event_id>/participants.csv")
    @admin_required
    def admin_csv(event_id):
        ev = event_by_id(event_id)
        rows = get_db().execute("SELECT * FROM participants WHERE event_id=? ORDER BY id", (event_id,)).fetchall()
        buf = io.StringIO()
        buf.write("﻿")  # so Excel reads UTF-8 names correctly
        w = csv.writer(buf)
        zone = app.config["DISPLAY_TZ"]
        w.writerow(["Full name", "Email", f"Added at ({zone})", "Email status", f"Email sent at ({zone})",
                    "Download link"])
        base = app.config["BASE_URL"]
        for r in rows:
            w.writerow([r["full_name"], r["email"] or "", localtime(r["created_at"], "%Y-%m-%d %H:%M"),
                        EMAIL_STATUSES.get(r["email_status"], r["email_status"]),
                        localtime(r["email_sent_at"], "%Y-%m-%d %H:%M"), f"{base}/c/{r['cert_code']}/{r['token']}"])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="participants-{ev["slug"]}.csv"'})

    def participant_or_404(pid):
        p = get_db().execute("SELECT * FROM participants WHERE id=?", (pid,)).fetchone()
        if p is None:
            abort(404)
        return p

    @app.post("/admin/participants/<int:pid>/resend")
    @admin_required
    def admin_resend(pid):
        p = participant_or_404(pid)
        if not p["email"]:
            flash(f"{p['full_name']} has no email address. Add one with Fix first.", "warn")
            return redirect(url_for("admin_participants", event_id=p["event_id"]))
        get_db().execute("UPDATE participants SET email_status='queued', email_attempts=0, next_attempt_at=NULL, "
                         "email_error=NULL WHERE id=?", (pid,))
        get_db().commit()
        wake_mailer()
        flash(f"Re-sending to {p['email']}.", "ok")
        return redirect(url_for("admin_participants", event_id=p["event_id"]))

    @app.post("/admin/sessions/<int:event_id>/resend-failed")
    @admin_required
    def admin_resend_failed(event_id):
        n = get_db().execute("UPDATE participants SET email_status='queued', email_attempts=0, next_attempt_at=NULL "
                             "WHERE event_id=? AND email_status='failed'", (event_id,)).rowcount
        get_db().commit()
        wake_mailer()
        flash(f"Re-queued {n} failed email(s).", "ok")
        return redirect(url_for("admin_participants", event_id=event_id))

    @app.post("/admin/sessions/<int:event_id>/send-unsent")
    @admin_required
    def admin_send_unsent(event_id):
        """Email every participant who has an address but hasn't been emailed (e.g. imported without sending)."""
        event_by_id(event_id)
        n = get_db().execute("UPDATE participants SET email_status='queued', email_attempts=0, next_attempt_at=NULL, "
                             "email_error=NULL WHERE event_id=? AND email IS NOT NULL AND email_status='none'",
                             (event_id,)).rowcount
        get_db().commit()
        wake_mailer()
        flash(f"Emailing {n} certificate{'s' if n != 1 else ''}.", "ok")
        return redirect(url_for("admin_participants", event_id=event_id))

    @app.post("/admin/participants/<int:pid>/fix")
    @admin_required
    def admin_fix(pid):
        """Correct a typo in a name or email, regenerate the PDF and send it again (if there is an email)."""
        p = participant_or_404(pid)
        ev = event_by_id(p["event_id"])
        name = clean_name(request.form.get("full_name")) or p["full_name"]
        email = (request.form.get("email") or "").strip().lower() or None
        if email and not EMAIL_RE.match(email):
            flash("That email address isn't valid.", "warn")
            return redirect(url_for("admin_participants", event_id=ev["id"]))
        db = get_db()
        pdf_name = p["pdf_file"] or f"{ev['id']}-{p['cert_code']}.pdf"
        (cert_dir / pdf_name).write_bytes(render.render_certificate(ev, name, tpl_dir, p["name_layout"]))
        db.execute("UPDATE participants SET full_name=?, email=?, pdf_file=?, email_status=?, email_attempts=0, "
                   "next_attempt_at=NULL, email_error=NULL WHERE id=?",
                   (name, email, pdf_name, "queued" if email else "none", pid))
        db.commit()
        if email:
            wake_mailer()
            flash(f"Updated and re-sent the certificate to {email}.", "ok")
        else:
            flash(f"Updated the certificate for {name}.", "ok")
        return redirect(url_for("admin_participants", event_id=ev["id"]))

    @app.post("/admin/participants/<int:pid>/delete")
    @admin_required
    def admin_delete_participant(pid):
        p = participant_or_404(pid)
        if p["pdf_file"]:
            (cert_dir / p["pdf_file"]).unlink(missing_ok=True)
        get_db().execute("DELETE FROM participants WHERE id=?", (pid,))
        get_db().commit()
        flash(f"Removed {p['full_name']}. Their certificate link no longer works.", "ok")
        return redirect(url_for("admin_participants", event_id=p["event_id"]))

    @app.get("/admin/participants/<int:pid>/pdf")
    @admin_required
    def admin_pdf(pid):
        p = participant_or_404(pid)
        return send_file(pdf_path(p), mimetype="application/pdf", as_attachment=request.args.get("dl") == "1",
                         download_name=f"Certificate_{safe_filename(p['full_name'])}.pdf")

    def chosen_participants(event_id):
        """The session's participants, or only the ticked ones when the form posts ids; by name.

        Returns the rows, or None after flashing why there's nothing to download.
        """
        db = get_db()
        if request.method == "POST":
            ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()]
            if not ids:
                flash("Tick at least one participant to download.", "warn")
                return None
            rows = db.execute(f"SELECT * FROM participants WHERE event_id=? AND id IN ({','.join('?' * len(ids))}) "
                              "ORDER BY full_name", [event_id] + ids).fetchall()
        else:
            rows = db.execute("SELECT * FROM participants WHERE event_id=? ORDER BY full_name", (event_id,)).fetchall()
        if not rows:
            flash("There are no certificates to download yet.", "warn")
            return None
        return rows

    @app.route("/admin/sessions/<int:event_id>/certificates.pdf", methods=["GET", "POST"])
    @admin_required
    def admin_combined_pdf(event_id):
        """One PDF with a page per participant (all, or the ticked ones), in the session's current design."""
        ev = event_by_id(event_id)
        rows = chosen_participants(event_id)
        if rows is None:
            return redirect(url_for("admin_participants", event_id=event_id))
        out = tempfile.TemporaryFile()
        render.render_many(ev, [(p["full_name"], p["name_layout"]) for p in rows], tpl_dir, out,
                           title=f"Certificates - {ev['name']}")
        out.seek(0)
        return send_file(out, mimetype="application/pdf", as_attachment=True,
                         download_name=f"certificates-{ev['slug']}.pdf")

    @app.route("/admin/sessions/<int:event_id>/certificates.zip", methods=["GET", "POST"])
    @admin_required
    def admin_zip(event_id):
        """Each certificate as its own PDF file, all in one ZIP (all, or the ticked ones)."""
        ev = event_by_id(event_id)
        rows = chosen_participants(event_id)
        if rows is None:
            return redirect(url_for("admin_participants", event_id=event_id))
        worker = app.extensions.get("mail_worker")
        # certificates made before the design last changed would show the name in its old place
        stale = [p["id"] for p in rows if p["pdf_file"] and mailer.is_outdated(cert_dir / p["pdf_file"], ev)]
        if stale and worker:
            get_db().execute(f"UPDATE participants SET pdf_file=NULL, pdf_claimed_at=NULL "
                             f"WHERE id IN ({','.join('?' * len(stale))})", stale)
            get_db().commit()
            wake_mailer()
        waiting = sum(1 for p in rows if not p["pdf_file"]) + len(stale)
        if waiting and worker:
            # making hundreds here would outlast the server's request time limit; the worker is on it
            flash(f"{waiting} of these certificates are still being made in the current design. "
                  "Try again in a minute.", "warn")
            return redirect(url_for("admin_participants", event_id=event_id))
        # built on disk, not in memory: a few hundred certificates can be larger than the server's RAM
        out = tempfile.TemporaryFile()
        used = set()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as zf:  # PDFs are already compressed
            for p in rows:
                base = f"Certificate_{safe_filename(p['full_name'])}"
                name, n = f"{base}.pdf", 2
                while name.lower() in used:
                    name, n = f"{base}_{n}.pdf", n + 1
                used.add(name.lower())
                zf.write(pdf_path(p, ev), name)
        out.seek(0)
        return send_file(out, mimetype="application/zip", as_attachment=True,
                         download_name=f"certificates-{ev['slug']}.zip")

    @app.route("/admin/sessions/<int:event_id>/import", methods=["GET", "POST"])
    @admin_required
    def admin_import(event_id):
        """Create certificates for every name in an Excel or CSV file."""
        ev = event_by_id(event_id)
        if not ev["template_file"]:
            flash("Upload a certificate design first.", "warn")
            return redirect(url_for("admin_edit", event_id=event_id))
        result = None
        if request.method == "POST":
            upload = request.files.get("file")
            if upload is None or not upload.filename:
                flash("Choose an Excel or CSV file to upload.", "warn")
                return redirect(url_for("admin_import", event_id=event_id))
            try:
                people, problems = bulk.read_people(upload.read(), upload.filename, EMAIL_RE)
            except bulk.BulkImportError as exc:
                flash(str(exc), "warn")
                return redirect(url_for("admin_import", event_id=event_id))
            send = bool(request.form.get("send_email"))
            db = get_db()
            added = resent = 0
            for person in people:
                name = render.format_name(clean_name(person["name"]), ev["name_case"])
                email = person["email"] or None
                if len(name) < 2 or not re.search(r"[^\W\d_]", name):
                    problems.append((person["row"], f"“{person['name'] or '(empty)'}” isn't a name, skipped"))
                    continue
                if len(name) > 80:
                    problems.append((person["row"], f"“{name[:30]}…” is longer than 80 characters, skipped"))
                    continue
                # a name + email pair that's already in this session isn't added twice (so uploading the same file
                # again is safe), but its existing certificate is emailed again; one email may have several names
                dup = db.execute("SELECT id, email_status FROM participants WHERE event_id=? AND full_name=? "
                                 "AND email IS ?", (event_id, name, email)).fetchone()
                if dup:
                    if send and email:
                        if dup["email_status"] not in ("queued", "sending"):
                            db.execute("UPDATE participants SET email_status='queued', email_attempts=0, "
                                       "next_attempt_at=NULL, email_error=NULL WHERE id=?", (dup["id"],))
                        resent += 1
                    else:
                        problems.append((person["row"], f"{name} is already in this session, not added again"))
                    continue
                db.execute("INSERT INTO participants (event_id, full_name, email, cert_code, token, created_at, "
                           "email_status) VALUES (?,?,?,?,?,?,?)",
                           (event_id, name, email, new_code(db), secrets.token_urlsafe(18), now_iso(),
                            "queued" if send and email else "none"))
                added += 1
            db.commit()
            wake_mailer()
            problems.sort()
            result = {"added": added, "resent": resent, "problems": problems,
                      "emailing": send and any(p["email"] for p in people)}
        return render_template("admin/import.html", ev=ev, result=result)

    @app.get("/admin/import-example.csv")
    @admin_required
    def admin_import_example():
        return Response(bulk.example_csv(), mimetype="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="names-example.csv"'})

    @app.get("/admin/sessions/<int:event_id>/done-preview")
    @admin_required
    def admin_done_preview(event_id):
        """The thank-you page as a participant sees it, with a sample name."""
        return done_preview_page(event_by_id(event_id))

    def done_preview_page(ev):
        p = {"full_name": "Nur Aisyah binti Rahman", "email": "aisyah@example.com", "email_status": "sent",
             "cert_code": "", "token": ""}
        return render_template("public/done.html", ev=ev, p=p, texts=done_texts(ev, p["full_name"]), preview=True)

    @app.post("/admin/done-preview")
    @admin_required
    def admin_done_preview_live():
        """The thank-you page from the session form's current (unsaved) values, for the preview on that form."""
        f = request.form
        url = (f.get("done_button_url") or "").strip()[:500]
        label = (f.get("done_button_label") or "").strip()[:60]
        ev = {"name": (f.get("name") or "").strip() or "Your session", "client_name": (f.get("client_name") or "").strip(),
              "event_date": (f.get("event_date") or "").strip(),
              "done_heading": (f.get("done_heading") or "").strip()[:120],
              "done_title": (f.get("done_title") or "").strip()[:160],
              "done_message": (f.get("done_message") or "").replace("\r\n", "\n").strip()[:3000],
              "done_button_label": label, "done_button_url": url if re.match(r"^https?://\S+$", url) else "",
              "done_show_download": 1 if f.get("done_show_download") else 0,
              "done_show_view": 1 if f.get("done_show_view") else 0}
        return done_preview_page(ev)

    # ================================================================ admin: fonts

    @app.route("/admin/fonts", methods=["GET", "POST"])
    @admin_required
    def admin_fonts():
        db = get_db()
        if request.method == "POST":
            upload = request.files.get("font")
            if upload is None or not upload.filename:
                flash("Choose a font file to upload.", "warn")
                return redirect(url_for("admin_fonts"))
            data = upload.read()
            if len(data) > 10 * 1024 * 1024:
                flash("That font file is larger than 10 MB.", "warn")
                return redirect(url_for("admin_fonts"))
            try:
                own_name = render.check_font(data)
            except render.FontError as exc:
                flash(str(exc), "warn")
                return redirect(url_for("admin_fonts"))
            name = (request.form.get("name") or "").strip()[:60] or own_name or Path(upload.filename).stem[:60]
            key = f"{render.UPLOADED_PREFIX}{secrets.token_hex(6)}"
            (font_dir / f"{key}.ttf").write_bytes(data)
            db.execute("INSERT INTO fonts (key, name, created_at) VALUES (?,?,?)", (key, name, now_iso()))
            db.commit()
            flash(f"Added the font “{name}”. Pick it under Certificate design → Font.", "ok")
            return redirect(url_for("admin_fonts"))
        fonts = db.execute(
            "SELECT f.*, (SELECT COUNT(*) FROM events e WHERE e.name_font=f.key) AS n_used "
            "FROM fonts f ORDER BY f.name").fetchall()
        return render_template("admin/fonts.html", fonts=fonts, builtin=render.FONTS)

    @app.post("/admin/fonts/<key>/delete")
    @admin_required
    def admin_font_delete(key):
        db = get_db()
        row = db.execute("SELECT * FROM fonts WHERE key=?", (key,)).fetchone()
        if row is None:
            abort(404)
        # sessions using it go back to the default font; certificates already made keep the old look
        n = db.execute("UPDATE events SET name_font=?, design_updated_at=? WHERE name_font=?",
                       (render.DEFAULT_FONT, now_iso(), key)).rowcount
        db.execute("DELETE FROM fonts WHERE key=?", (key,))
        db.commit()
        (font_dir / f"{key}.ttf").unlink(missing_ok=True)
        flash(f"Deleted “{row['name']}”." + (f" {n} session(s) now use {render.FONTS[render.DEFAULT_FONT][0]}."
                                             if n else ""), "ok")
        return redirect(url_for("admin_fonts"))

    @app.get("/admin/fonts/<key>.ttf")
    @admin_required
    def admin_font_file(key):
        path = render.font_path(key)
        if path is None or key in render.FONTS:
            abort(404)
        return send_file(path, mimetype="font/ttf", max_age=86400)

    # ================================================================ admin: email pictures and preview

    picture_dir = data / mailer.PICTURE_DIR
    picture_dir.mkdir(parents=True, exist_ok=True)

    @app.post("/admin/email-pictures")
    @admin_required
    def admin_email_picture_upload():
        """Store a picture for a certificate email; returns the key the message refers to it by."""
        upload = request.files.get("picture")
        if upload is None or not upload.filename:
            return jsonify(error="Choose a picture to upload."), 400
        raw = upload.read()
        if len(raw) > 8 * 1024 * 1024:
            return jsonify(error="That picture is larger than 8 MB."), 400
        try:
            img = Image.open(io.BytesIO(raw))
            img.load()
        except Exception:  # noqa: BLE001
            return jsonify(error="That file isn't a picture. Use PNG, JPG or GIF."), 400
        key = secrets.token_hex(6)
        if img.format == "GIF" and len(raw) <= 3 * 1024 * 1024:
            (picture_dir / f"{key}.gif").write_bytes(raw)  # kept as it is, so animations still play
        else:
            if img.width > 1200:  # wider than any email is shown; keeps emails small
                img.thumbnail((1200, 100000), Image.LANCZOS)
            out = io.BytesIO()
            if img.mode in ("RGBA", "LA", "P") and (img.mode != "P" or "transparency" in img.info):
                img.convert("RGBA").save(out, "PNG", optimize=True)
                ext = "png"
            else:
                img.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
                ext = "jpg"
            (picture_dir / f"{key}.{ext}").write_bytes(out.getvalue())
        return jsonify(key=key)

    @app.get("/admin/email-pictures/<key>")
    @admin_required
    def admin_email_picture(key):
        path = mailer.picture_file(picture_dir, key)
        if path is None:
            abort(404)
        return send_file(path, max_age=86400)

    @app.post("/admin/email-preview")
    @admin_required
    def admin_email_preview():
        """The certificate email as a participant receives it, from the session form's current (unsaved) text."""
        f = request.form
        ev = {"name": (f.get("name") or "").strip() or "Your session", "client_name": (f.get("client_name") or "").strip(),
              "event_date": (f.get("event_date") or "").strip()}
        p = {"full_name": "Nur Aisyah binti Rahman", "cert_code": "SAMPLE", "token": "preview"}
        values = mailer.message_values(app.config["BASE_URL"], ev, p)
        subject = mailer.fill((f.get("email_subject") or mailer.DEFAULT_SUBJECT), values)
        body = mailer.fill((f.get("email_body") or mailer.DEFAULT_BODY).replace("\r\n", "\n"), values)
        html_body = mailer.wrap_html(mailer.body_html(
            body, lambda k: url_for("admin_email_picture", key=k) if mailer.picture_file(picture_dir, k) else None))
        cfg = mailer.mail_settings(get_db(), app.config)
        return render_template("admin/email_preview.html", subject=subject, sender=cfg["MAIL_FROM"],
                               html_body=html_body, filename=f"Certificate_{safe_filename(p['full_name'])}.pdf")

    # ================================================================ admin: email

    @app.route("/admin/email", methods=["GET", "POST"])
    @admin_required
    def admin_email():
        db = get_db()
        result, errors, form = None, {}, None
        action = request.form.get("action") if request.method == "POST" else None
        if action == "save":
            form = {k: (request.form.get(k) or "").strip() for k in (
                "from_name", "from_email", "smtp_host", "smtp_port", "smtp_user", "security")}
            security = form["security"] if form["security"] in ("starttls", "ssl", "none") else "starttls"
            if not EMAIL_RE.match(form["from_email"]):
                errors["from_email"] = "Enter the address emails should come from."
            port = form["smtp_port"] or ("465" if security == "ssl" else "587")
            if form["smtp_host"] and not (port.isdigit() and 0 < int(port) < 65536):
                errors["smtp_port"] = "Use a port number such as 587 or 465."
            if not errors:
                values = {"MAIL_FROM": mailer.format_sender(form["from_name"][:100], form["from_email"]),
                          "SMTP_HOST": form["smtp_host"],
                          "SMTP_PORT": int(port), "SMTP_USER": form["smtp_user"],
                          "SMTP_SSL": security == "ssl", "SMTP_STARTTLS": security == "starttls"}
                # the password field is left blank to keep the saved one
                if request.form.get("smtp_password", "").strip():
                    values["SMTP_PASSWORD"] = request.form["smtp_password"].strip()
                mailer.save_mail_settings(db, app.config["SECRET_KEY"], values)
                flash("Email settings saved. New emails use them straight away.", "ok")
                return redirect(url_for("admin_email"))
        cfg = mailer.mail_settings(db, app.config)
        if action == "test":
            to = (request.form.get("to") or "").strip()
            if not EMAIL_RE.match(to):
                result = ("warn", "Enter a valid address to send the test to.")
            else:
                from email.message import EmailMessage
                msg = EmailMessage()
                msg["Subject"] = f"{app.config['APP_NAME']} test email"
                msg["From"] = cfg["MAIL_FROM"]
                msg["To"] = to
                msg["Auto-Submitted"] = "auto-generated"
                msg.set_content("If you can read this, certificate emails will be delivered.")
                try:
                    mailer.deliver(cfg, msg, Path(app.config["DATA_DIR"]) / "outbox")
                    result = ("ok", f"Test email sent to {to}." if cfg["SMTP_HOST"]
                              else "Outbox mode: the test email was saved to data/outbox instead of being sent.")
                except Exception as exc:  # noqa: BLE001
                    result = ("warn", f"Sending failed: {exc.__class__.__name__}: {exc}")
        if form is None:
            name, addr = parseaddr(cfg["MAIL_FROM"])
            form = {"from_name": name, "from_email": addr,
                    "smtp_host": cfg["SMTP_HOST"], "smtp_port": str(cfg["SMTP_PORT"]), "smtp_user": cfg["SMTP_USER"],
                    "security": "ssl" if cfg["SMTP_SSL"] else ("starttls" if cfg["SMTP_STARTTLS"] else "none")}
        stats = {r["email_status"]: r["n"] for r in db.execute(
            "SELECT email_status, COUNT(*) n FROM participants GROUP BY email_status")}
        return render_template("admin/email.html", result=result, stats=stats, cfg=cfg, form=form, errors=errors,
                               has_password=bool(cfg["SMTP_PASSWORD"]))

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)),
                    debug=os.environ.get("FLASK_DEBUG") == "1", use_reloader=False)
