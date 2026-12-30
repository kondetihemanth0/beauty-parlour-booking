
import os
import csv
import io
import re
import html
import smtplib
import base64
import urllib.request
import urllib.parse

from datetime import datetime, date, timedelta
from email.message import EmailMessage
from functools import wraps
from zoneinfo import ZoneInfo

import click

from flask import (
    Flask, render_template as view, request, redirect,
    url_for, session, flash, abort, jsonify, Response
)

from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from itsdangerous import URLSafeTimedSerializer, BadData
from sqlalchemy.exc import IntegrityError
from werkzeug.security import (
    generate_password_hash as hashpw,
    check_password_hash as checkpw
)
from dotenv import load_dotenv


# --------------------------------------------------
# APPLICATION CONFIGURATION
# --------------------------------------------------

load_dotenv()

app = Flask(__name__)

# Vercel's project directory is read-only.
# Use /tmp for temporary SQLite testing.
# Database configuration for local Windows and Vercel
if os.getenv("VERCEL"):
    database_url = os.getenv("DATABASE_URL", "sqlite:////tmp/parlour.db")
else:
    os.makedirs(app.instance_path, exist_ok=True)

    database_url = os.getenv(
        "DATABASE_URL",
        "sqlite:///" + os.path.join(app.instance_path, "parlour.db").replace("\\", "/")
    )

# Support older PostgreSQL connection URL format and force psycopg2 driver
if database_url.startswith("postgres://"):
    database_url = database_url.replace(
        "postgres://",
        "postgresql+psycopg2://",
        1
    )
elif database_url.startswith("postgresql://"):
    database_url = database_url.replace(
        "postgresql://",
        "postgresql+psycopg2://",
        1
    )

app.config.update(
    SECRET_KEY=os.environ["SECRET_KEY"],
    SQLALCHEMY_DATABASE_URI=database_url,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("HTTPS") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=2)
)

db = SQLAlchemy(app)
CSRFProtect(app)

TZ = ZoneInfo("Asia/Kolkata")

now = lambda: datetime.now(TZ).replace(tzinfo=None)

STATUSES = [
    "Pending",
    "Confirmed",
    "Completed",
    "Cancelled"
]

HOURS = [
    (h, h + 1)
    for h in (9, 10, 11, 12, 14, 15, 16, 17)
]


# --------------------------------------------------
# DATABASE MODELS
# --------------------------------------------------

class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    phone = db.Column(db.String(15), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created = db.Column(db.DateTime, default=now)

    bookings = db.relationship(
        "Booking",
        backref="user",
        cascade="all,delete"
    )


class Admin(db.Model):
    __tablename__ = "admins"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), default="admin")


class Service(db.Model):
    __tablename__ = "services"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.String(300))
    price = db.Column(db.Integer, nullable=False)
    image = db.Column(db.String(300))
    active = db.Column(db.Boolean, default=True)


class Slot(db.Model):
    __tablename__ = "available_slots"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    start = db.Column(db.Integer, nullable=False)
    end = db.Column(db.Integer, nullable=False)
    available = db.Column(db.Boolean, default=True)

    __table_args__ = (
        db.UniqueConstraint("date", "start"),
    )


class Booking(db.Model):
    __tablename__ = "bookings"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    service_id = db.Column(db.ForeignKey("services.id"), nullable=False)

    name = db.Column(db.String(80))
    phone = db.Column(db.String(15))
    email = db.Column(db.String(120))

    date = db.Column(db.Date, nullable=False)
    start = db.Column(db.Integer, nullable=False)

    message = db.Column(db.String(500))
    status = db.Column(db.String(10), default="Pending")
    slot_key = db.Column(db.String(20), unique=True)

    created = db.Column(db.DateTime, default=now)

    service = db.relationship(Service)

    code = property(lambda s: f"BP{s.id:06d}")
    day = property(lambda s: s.date.strftime("%A"))
    time = property(lambda s: label(s.start))

    cancellable = property(
        lambda s: (
            s.status in ("Pending", "Confirmed")
            and starts(s.date, s.start) > now()
        )
    )


# --------------------------------------------------
# HELPER FUNCTIONS
# --------------------------------------------------

def label(h):
    def f(x):
        return f"{(x - 1) % 12 + 1}:00 {'AM' if x < 12 else 'PM'}"

    return f"{f(h)} – {f(h + 1)}"


def starts(d, h):
    return datetime(d.year, d.month, d.day, h)


def slots_for(d):
    if not Slot.query.filter_by(date=d).first():
        db.session.add_all(
            Slot(date=d, start=a, end=b)
            for a, b in HOURS
        )
        db.session.commit()

    return Slot.query.filter_by(date=d).order_by(Slot.start).all()


def free(d, keep=None):
    if d < now().date() or d > now().date() + timedelta(days=60):
        return []

    taken = {
        b.start
        for b in Booking.query.filter(
            Booking.date == d,
            Booking.status != "Cancelled",
            Booking.id != (keep or 0)
        )
    }

    return [
        s.start
        for s in slots_for(d)
        if s.available
        and s.start not in taken
        and starts(d, s.start) > now()
    ]


def set_status(b, status):
    b.status = status

    b.slot_key = (
        None
        if status == "Cancelled"
        else f"{b.date}|{b.start}"
    )


def save():
    try:
        db.session.commit()
        return True

    except IntegrityError:
        db.session.rollback()
        return False


# --------------------------------------------------
# EMAIL AND SMS
# --------------------------------------------------

def send_email(to, subject, body, html_body=None):
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", 587) or 587)
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip() or user

    if not host or not sender or not to:
        print(
            f"\n[EMAIL not configured] To: {to}\n"
            f"Subject: {subject}\n{body}\n"
        )
        return False

    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m.set_content(body)
    if html_body:
        m.add_alternative(html_body, subtype="html")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as s:
                if user and password:
                    s.login(user, password)
                s.send_message(m)
        else:
            with smtplib.SMTP(host, port, timeout=10) as s:
                s.ehlo()
                if s.has_extn("starttls"):
                    s.starttls()
                    s.ehlo()
                if user and password:
                    s.login(user, password)
                s.send_message(m)

        return True

    except Exception as e:
        app.logger.error("Email failed: %s", e)
        return False


def send_sms(phone, body):
    sid, token, sender = (
        os.getenv(k)
        for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM")
    )

    if not all((sid, token, sender)):
        return

    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        urllib.parse.urlencode({
            "From": sender,
            "To": "+91" + phone[-10:],
            "Body": body
        }).encode(),
        {
            "Authorization": "Basic " + base64.b64encode(
                f"{sid}:{token}".encode()
            ).decode()
        }
    )

    try:
        urllib.request.urlopen(req, timeout=10)

    except Exception as e:
        app.logger.error("SMS failed: %s", e)


def notify(b):
    date_str = f"{b.day}, {b.date:%d %b %Y}"
    subject = f"Glow Studio Booking {b.code} ({b.status}) - {date_str} at {b.time}"
    notes_line = f"\nNotes: {b.message}" if b.message else ""

    text_body = (
        f"Hi {b.name},\n\n"
        f"Your Glow Studio appointment details:\n"
        f"Booking Code: {b.code}\n"
        f"Service: {b.service.name}\n"
        f"Day & Date: {date_str}\n"
        f"Time: {b.time}\n"
        f"Status: {b.status}"
        f"{notes_line}\n\n"
        f"Thank you for choosing Glow Studio!"
    )

    notes_html = (
        f"<p><strong>Notes:</strong> {html.escape(b.message)}</p>"
        if b.message else ""
    )
    html_body = (
        f"<div style='font-family:Arial,sans-serif;max-width:520px;line-height:1.5;color:#222;'>"
        f"<h2 style='color:#b85d7b;margin-bottom:8px;'>Glow Studio Appointment {html.escape(b.status)}</h2>"
        f"<p>Hi {html.escape(b.name)},</p>"
        f"<p>Your slot has been booked with the following details:</p>"
        f"<table style='border-collapse:collapse;width:100%;margin:12px 0;'>"
        f"<tr><td style='padding:6px 0;color:#555;'><strong>Booking Code</strong></td><td>{html.escape(b.code)}</td></tr>"
        f"<tr><td style='padding:6px 0;color:#555;'><strong>Service</strong></td><td>{html.escape(b.service.name)}</td></tr>"
        f"<tr><td style='padding:6px 0;color:#555;'><strong>Day &amp; Date</strong></td><td>{html.escape(date_str)}</td></tr>"
        f"<tr><td style='padding:6px 0;color:#555;'><strong>Time</strong></td><td>{html.escape(b.time)}</td></tr>"
        f"<tr><td style='padding:6px 0;color:#555;'><strong>Status</strong></td><td>{html.escape(b.status)}</td></tr>"
        f"</table>"
        f"{notes_html}"
        f"<p style='color:#666;font-size:13px;'>Thank you for choosing Glow Studio!</p>"
        f"</div>"
    )

    sent = send_email(b.email, subject, text_body, html_body=html_body)

    sms_message = (
        f"Glow Studio booking {b.code} ({b.status}): "
        f"{b.service.name} on {date_str}, {b.time}."
    )
    send_sms(b.phone, sms_message)

    return sent


# --------------------------------------------------
# LOGIN DECORATORS
# --------------------------------------------------

def customer(f):
    @wraps(f)
    def w(*a, **k):
        u = db.session.get(User, session.get("uid", 0))

        if not u:
            session.clear()
            return redirect(url_for("login"))

        return f(u, *a, **k)

    return w


def admin(f):
    @wraps(f)
    def w(*a, **k):
        if not db.session.get(Admin, session.get("aid", 0)):
            return redirect(url_for("admin_login"))

        return f(*a, **k)

    return w


def sign_in(key, value):
    session.clear()
    session[key] = value
    session.permanent = True


def details():
    f = request.form

    n = f.get("name", "").strip()
    e = f.get("email", "").strip().lower()
    p = re.sub(r"\D", "", f.get("phone", ""))[-10:]

    ok = (
        2 <= len(n) <= 80
        and len(e) <= 120
        and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)
        and len(p) == 10
    )

    return (n, e, p) if ok else None


def good_password():
    p = request.form.get("password", "")

    return (
        len(p) >= 8
        and p == request.form.get("confirm")
    )


# --------------------------------------------------
# CUSTOMER AUTHENTICATION
# --------------------------------------------------

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        d = details()

        if not d or not good_password():
            flash(
                "Check your details. Passwords need 8+ characters and must match.",
                "danger"
            )

        else:
            db.session.add(
                User(
                    name=d[0],
                    email=d[1],
                    phone=d[2],
                    password_hash=hashpw(request.form["password"])
                )
            )

            if save():
                flash("Account created. Please log in.", "success")
                return redirect(url_for("login"))

            flash(
                "That email or phone number is already registered.",
                "danger"
            )

    return view("auth.html", mode="signup")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        i = request.form.get("identity", "").strip().lower()

        u = User.query.filter(
            (User.email == i) | (User.phone == i[-10:])
        ).first()

        if u and checkpw(
            u.password_hash,
            request.form.get("password", "")
        ):
            sign_in("uid", u.id)
            return redirect(url_for("home"))

        flash("Wrong email/phone or password.", "danger")

    return view("auth.html", mode="login")


signer = lambda: URLSafeTimedSerializer(
    app.secret_key,
    salt="reset"
)


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        u = User.query.filter_by(
            email=request.form.get("email", "").strip().lower()
        ).first()

        if u:
            token = signer().dumps([
                u.id,
                u.password_hash[-12:]
            ])

            base = os.getenv(
                "BASE_URL",
                "http://127.0.0.1:5000"
            )

            send_email(
                u.email,
                "Reset your password",
                base + url_for("reset", token=token)
            )

        flash(
            "If that email is registered, a reset link has been sent.",
            "success"
        )

    return view("auth.html", mode="forgot")


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset(token):
    try:
        uid, mark = signer().loads(token, max_age=1800)

    except BadData:
        abort(400)

    u = db.session.get(User, uid)

    if not u or u.password_hash[-12:] != mark:
        abort(400)

    if request.method == "POST":
        if good_password():
            u.password_hash = hashpw(request.form["password"])
            db.session.commit()

            flash("Password changed.", "success")
            return redirect(url_for("login"))

        flash(
            "Passwords need 8+ characters and must match.",
            "danger"
        )

    return view("auth.html", mode="reset")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------
# CUSTOMER PAGES
# --------------------------------------------------

@app.route("/")
@customer
def home(u):
    return view(
        "home.html",
        services=Service.query.filter_by(active=True).limit(6).all(),
        u=u
    )


@app.route("/services")
def services():
    return view(
        "services.html",
        services=Service.query.filter_by(active=True).all()
    )


@app.route("/about")
def about():
    return view("info.html", page="about")


@app.route("/help", methods=["GET", "POST"])
def help_page():
    if request.method == "POST":
        msg = request.form.get("message", "").strip()[:1000]

        ok = msg and send_email(
            os.getenv("SUPPORT_EMAIL", "support@example.com"),
            "Contact form",
            f"{request.form.get('email', '')[:120]}\n\n{msg}"
        )

        flash(
            "Message sent." if ok else "Message not sent. Please call or email us.",
            "success" if ok else "danger"
        )

    return view("info.html", page="help")


@app.route("/api/slots")
@customer
def api_slots(u):
    try:
        d = date.fromisoformat(request.args.get("date", ""))

    except ValueError:
        return jsonify([])

    return jsonify([
        {"value": h, "label": label(h)}
        for h in free(d)
    ])


@app.route("/book", methods=["GET", "POST"])
@customer
def book(u):
    if request.method == "POST":
        f = request.form
        d = details()

        try:
            day = date.fromisoformat(f["date"])
            start = int(f["start"])
            raw_sids = f.getlist("services") or ([f["service"]] if f.get("service") else [])
            sids = list(dict.fromkeys(int(x) for x in raw_sids))

        except (KeyError, ValueError):
            day = None
            sids = []

        selected = (
            [db.session.get(Service, x) for x in sids]
            if day and sids else []
        )
        selected = [x for x in selected if x and x.active]

        if not d or not selected or len(selected) != len(sids) or start not in free(day):
            flash(
                "Check every field. Select at least one service and an available slot.",
                "danger"
            )

        else:
            s = selected[0]
            user_msg = f.get("message", "").strip()
            if len(selected) > 1:
                names = ", ".join(x.name for x in selected)
                total = sum(x.price for x in selected)
                prefix = f"Services: {names} (Total: ₹{total})"
                full_msg = f"{prefix} | {user_msg}" if user_msg else prefix
            else:
                full_msg = user_msg

            b = Booking(
                user_id=u.id,
                service_id=s.id,
                name=d[0],
                email=u.email,
                phone=u.phone,
                date=day,
                start=start,
                message=full_msg[:500]
            )

            set_status(b, "Pending")
            db.session.add(b)

            if save():
                sent = notify(b)

                flash(
                    f"Booking received: {b.code}, {s.name}, "
                    f"{b.day} {day:%d %b}, {b.time}."
                    + (" Email sent." if sent else " Email could not be sent."),
                    "success"
                )

                return redirect(url_for("history"))

            flash(
                "That slot was just taken. Pick another.",
                "danger"
            )

    return view(
        "book.html",
        u=u,
        services=Service.query.filter_by(active=True).all(),
        today=now().date(),
        last=now().date() + timedelta(days=60)
    )


@app.route("/history")
@customer
def history(u):
    return view(
        "history.html",
        bookings=Booking.query.filter_by(user_id=u.id)
        .order_by(Booking.date.desc()).all()
    )


@app.post("/cancel/<int:bid>")
@customer
def cancel(u, bid):
    b = Booking.query.filter_by(
        id=bid,
        user_id=u.id
    ).first_or_404()

    if b.cancellable:
        set_status(b, "Cancelled")
        db.session.commit()
        notify(b)
        flash("Appointment cancelled.", "success")

    return redirect(url_for("history"))


@app.route("/profile", methods=["GET", "POST"])
@customer
def profile(u):
    if request.method == "POST":
        d = details()

        if d and checkpw(
            u.password_hash,
            request.form.get("password", "")
        ):
            u.name, u.email, u.phone = d

            flash(
                *(("Profile saved.", "success") if save()
                  else ("Email or phone already in use.", "danger"))
            )

        else:
            flash(
                "Check your details and current password.",
                "danger"
            )

    return view("profile.html", u=u)


# --------------------------------------------------
# ADMIN LOGIN AND DASHBOARD
# --------------------------------------------------

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        a = Admin.query.filter_by(
            username=request.form.get("identity", "")
        ).first()

        if a and checkpw(
            a.password_hash,
            request.form.get("password", "")
        ):
            sign_in("aid", a.id)
            return redirect(url_for("dashboard"))

        flash("Wrong username or password.", "danger")

    return view("auth.html", mode="admin")


def filtered():
    a = request.args
    q = Booking.query

    if a.get("q"):
        q = q.filter(
            Booking.name.icontains(a["q"], autoescape=True)
            | Booking.phone.contains(a["q"], autoescape=True)
        )

    if a.get("service", "").isdigit():
        q = q.filter_by(service_id=int(a["service"]))

    if a.get("user", "").isdigit():
        q = q.filter_by(user_id=int(a["user"]))

    try:
        q = q.filter_by(
            date=date.fromisoformat(a.get("date", ""))
        )

    except ValueError:
        pass

    return q.order_by(
        Booking.date.desc(),
        Booking.start
    ).all()


@app.route("/admin")
@admin
def dashboard():
    stats = {
        "Customers": User.query.count(),
        "Bookings": Booking.query.count()
    }

    stats.update({
        s: Booking.query.filter_by(status=s).count()
        for s in STATUSES
    })

    q = request.args.get("q", "")

    users = User.query.filter(
        User.name.icontains(q, autoescape=True)
        | User.phone.contains(q, autoescape=True)
    ).all()

    return view(
        "admin.html",
        stats=stats,
        bookings=filtered(),
        users=users,
        services=Service.query.all()
    )


@app.route("/admin/booking/<int:bid>", methods=["GET", "POST"])
@admin
def edit_booking(bid):
    b = db.get_or_404(Booking, bid)
    f = request.form

    if request.method == "POST":
        if f.get("delete"):
            db.session.delete(b)
            db.session.commit()
            return redirect(url_for("dashboard"))

        try:
            day = date.fromisoformat(f["date"])
            start = int(f["start"])
            sid = int(f["service"])
            status = f["status"]

        except (KeyError, ValueError):
            abort(400)

        d = details()

        moved = (
            (day, start) != (b.date, b.start)
            or b.status == "Cancelled"
        )

        if (
            not d
            or status not in STATUSES
            or not db.session.get(Service, sid)
            or (
                moved
                and status != "Cancelled"
                and start not in free(day, b.id)
            )
        ):
            flash(
                "Invalid details or unavailable slot.",
                "danger"
            )

        else:
            changed = moved or status != b.status

            b.name, b.email, b.phone = d
            b.date, b.start, b.service_id, b.message = (
                day,
                start,
                sid,
                f.get("message", "")[:500]
            )

            set_status(b, status)

            if save():
                if changed:
                    sent = notify(b)
                    flash(
                        "Booking updated."
                        + (" Email sent." if sent else " Email could not be sent."),
                        "success" if sent else "warning"
                    )
                else:
                    flash("Booking updated.", "success")

                return redirect(url_for("dashboard"))

            flash(
                "That slot is already booked.",
                "danger"
            )

    return view(
        "edit.html",
        b=b,
        services=Service.query.all(),
        statuses=STATUSES,
        hours=[(a, label(a)) for a, _ in HOURS]
    )


@app.post("/admin/user/<int:uid>/delete")
@admin
def delete_user(uid):
    db.session.delete(db.get_or_404(User, uid))
    db.session.commit()

    return redirect(url_for("dashboard"))


@app.route("/admin/services", methods=["GET", "POST"])
@admin
def manage_services():
    if request.method == "POST":
        f = request.form

        s = (
            db.get_or_404(Service, int(f["id"]))
            if f.get("id")
            else Service()
        )

        if (
            f.get("name", "").strip()
            and f.get("price", "").isdigit()
        ):
            s.name = f["name"].strip()
            s.price = int(f["price"])
            s.description = f.get("description", "")
            s.image = f.get("image", "")
            s.active = bool(f.get("active"))

            db.session.add(s)

            flash(
                *(("Service saved.", "success") if save()
                  else ("Name already exists.", "danger"))
            )

    return view(
        "manage.html",
        services=Service.query.all(),
        slots=None
    )


@app.route("/admin/slots", methods=["GET", "POST"])
@admin
def manage_slots():
    try:
        d = date.fromisoformat(
            request.values.get("date", "")
        )

    except ValueError:
        d = now().date()

    if request.method == "POST":
        s = db.get_or_404(
            Slot,
            int(request.form["id"])
        )

        s.available = not s.available
        db.session.commit()

    return view(
        "manage.html",
        slots=slots_for(d),
        day=d,
        label=label,
        services=None
    )


@app.route("/admin/export")
@admin
def export():
    out = io.StringIO()
    w = csv.writer(out)

    safe = lambda v: (
        "'" + v
        if str(v).startswith(("=", "+", "-", "@"))
        else v
    )

    w.writerow(
        "ID Name Phone Email Service Date Day Time Status Message".split()
    )

    for b in filtered():
        w.writerow(map(safe, [
            b.code,
            b.name,
            b.phone,
            b.email,
            b.service.name,
            b.date,
            b.day,
            b.time,
            b.status,
            b.message
        ]))

    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition":
            "attachment; filename=bookings.csv"
        }
    )


# --------------------------------------------------
# RESPONSE HEADERS
# --------------------------------------------------

@app.after_request
def private(r):
    if request.endpoint != "static":
        r.headers["Cache-Control"] = "no-store"

    return r


# --------------------------------------------------
# DEFAULT SERVICES
# --------------------------------------------------

SEED = [
    (
        "Hair Cutting and Styling",
        400,
        "Cut, blow-dry and styling to suit your face."
    ),
    (
        "Hair Spa",
        900,
        "Deep conditioning and scalp massage."
    ),
    (
        "Hair Coloring",
        1500,
        "Global colour or highlights."
    ),
    (
        "Facial",
        800,
        "Cleanse, exfoliate and mask for fresh skin."
    ),
    (
        "Skin Care",
        1000,
        "Treatment chosen for your skin type."
    ),
    (
        "Makeup",
        1800,
        "Party and occasion makeup."
    ),
    (
        "Bridal Makeup",
        12000,
        "Long-wearing bridal look."
    ),
    (
        "Manicure",
        500,
        "Nail shaping, cuticle care and polish."
    ),
    (
        "Pedicure",
        700,
        "Foot soak, scrub and polish."
    ),
    (
        "Waxing",
        600,
        "Smooth, gentle hair removal."
    ),
    (
        "Threading",
        80,
        "Precise brow and face shaping."
    ),
    (
        "Mehendi",
        700,
        "Hand designs, simple to festive."
    ),
    (
        "Saree Draping",
        500,
        "Neat pleats in your preferred style."
    ),
    (
        "Special Beauty Packages",
        3500,
        "Facial, manicure, pedicure and hair spa."
    )
]


# --------------------------------------------------
# DATABASE INITIALIZATION AND SERVICE SEEDING
# --------------------------------------------------

with app.app_context():
    db.create_all()

    if not Service.query.first():
        db.session.add_all(
            Service(
                name=n,
                price=p,
                description=t,
                image=(
                    f"/static/images/"
                    f"{n.lower().replace(' ', '-')}.jpg"
                )
            )
            for n, p, t in SEED
        )

        db.session.commit()


# --------------------------------------------------
# CREATE ADMIN COMMAND
# --------------------------------------------------

@app.cli.command("create-admin")
@click.option("--username", prompt=True)
@click.option("--email", prompt=True)
@click.password_option()
def create_admin(username, email, password):
    if len(password) < 10:
        raise click.ClickException(
            "Use at least 10 characters."
        )

    db.session.add(
        Admin(
            username=username,
            email=email,
            password_hash=hashpw(password)
        )
    )

    print(
        "Admin created."
        if save()
        else "Username or email already exists."
    )
