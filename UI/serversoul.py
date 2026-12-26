import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextvars import ContextVar
from pathlib import Path

from flask import Flask, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

base_dir = os.path.abspath(os.path.dirname(__file__))
sys.path.append(os.path.join(base_dir, ".."))
sys.path.append("/home/vicky-404/Desktop/Projects/SOZO")

import sozo.core.ai as sozo_ai
import sozo.core.database as sozo_db
import sozo.core.kosmo as sozo_kosmo
import sozo.core.repos as sozo_repos
from sozo.core.ai import generate_reflection
from sozo.core.database import backup_database, initialize_database
from sozo.core.kosmo import auto_schedule_tasks
from sozo.core.services import (
    add_event,
    compute_activity_patterns,
    get_stats,
    get_timeline,
    log_natural_events,
    show_today,
)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "soultrak-dev-secret")

SYNC_DIR = Path("/tmp/sozo-db-store")
RUNTIME_DIR = Path("/tmp/sozo-runtime")
AUTH_DB_PATH = RUNTIME_DIR / "auth.db"
SYNC_LOCK = threading.Lock()
USERNAME_RE = re.compile(r"^[a-z0-9_-]{3,20}$")

active_db_var: ContextVar[Path] = ContextVar("active_db_var", default=RUNTIME_DIR / "users" / "default.db")
active_groq_key_var: ContextVar[str] = ContextVar("active_groq_key_var", default="")


# --------------------------------------------------
# MULTI-TENANT MONKEYPATCH FOR SOZO CORE
# --------------------------------------------------

def _tenant_get_connection():
    db_path = active_db_var.get()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _tenant_get_groq_key():
    return active_groq_key_var.get() or os.environ.get("GROQ_API_KEY", "")


sozo_db.get_connection = _tenant_get_connection
sozo_repos.get_connection = _tenant_get_connection
sozo_kosmo.get_connection = _tenant_get_connection
sozo_ai.get_groq_api_key = _tenant_get_groq_key


# --------------------------------------------------
# AUTH DB & GITHUB SYNC
# --------------------------------------------------

def _auth_conn():
    AUTH_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(AUTH_DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_auth_db():
    with _auth_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                groq_api_key TEXT DEFAULT '',
                theme TEXT DEFAULT 'solo'
            )
            """
        )


def pull_all_from_github():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "users").mkdir(parents=True, exist_ok=True)
    repo_url = os.environ.get("GH_BACKUP_REPO", "").strip()
    if not repo_url:
        return
    with SYNC_LOCK:
        if not SYNC_DIR.exists():
            subprocess.run(["git", "clone", repo_url, str(SYNC_DIR)], check=False)
        else:
            subprocess.run(["git", "-C", str(SYNC_DIR), "pull", "--rebase"], check=False)

        remote_auth = SYNC_DIR / "auth.db"
        if remote_auth.exists():
            shutil.copy2(remote_auth, AUTH_DB_PATH)

        remote_users = SYNC_DIR / "users"
        if remote_users.exists():
            for db_file in remote_users.glob("*.db"):
                shutil.copy2(db_file, RUNTIME_DIR / "users" / db_file.name)


def push_to_github(username: str | None = None):
    if not os.environ.get("GH_BACKUP_REPO") or not SYNC_DIR.exists():
        return
    with SYNC_LOCK:
        (SYNC_DIR / "users").mkdir(parents=True, exist_ok=True)

        if AUTH_DB_PATH.exists():
            shutil.copy2(AUTH_DB_PATH, SYNC_DIR / "auth.db")
            subprocess.run(["git", "-C", str(SYNC_DIR), "add", "auth.db"], check=False)

        if username:
            user_runtime_db = RUNTIME_DIR / "users" / f"{username}.db"
            if user_runtime_db.exists():
                token = active_db_var.set(user_runtime_db)
                try:
                    backup_database(SYNC_DIR / "users" / f"{username}.db")
                finally:
                    active_db_var.reset(token)
                subprocess.run(["git", "-C", str(SYNC_DIR), "add", f"users/{username}.db"], check=False)

        diff = subprocess.run(["git", "-C", str(SYNC_DIR), "diff", "--cached", "--quiet"], check=False)
        if diff.returncode == 0:
            return

        subprocess.run(
            [
                "git", "-C", str(SYNC_DIR),
                "-c", "user.name=Sozo Sync",
                "-c", "user.email=sync@sozo.local",
                "commit", "-m", f"sync: {username or 'auth'}",
            ],
            check=False,
        )
        subprocess.run(["git", "-C", str(SYNC_DIR), "pull", "--rebase"], check=False)
        subprocess.run(["git", "-C", str(SYNC_DIR), "push", "-u", "origin", "HEAD"], check=False)


pull_all_from_github()
init_auth_db()


def _get_user(username: str):
    with _auth_conn() as conn:
        return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def _bind_user_context(user_row):
    username = user_row["username"]
    user_db = RUNTIME_DIR / "users" / f"{username}.db"

    # Migrate legacy single-user sozo.db to the first registered account if present
    legacy_db = SYNC_DIR / "sozo.db"
    if not user_db.exists() and legacy_db.exists():
        shutil.copy2(legacy_db, user_db)

    active_db_var.set(user_db)
    active_groq_key_var.set(user_row["groq_api_key"] or "")
    initialize_database()


# --------------------------------------------------
# AUTH ROUTES & REQUEST GUARD
# --------------------------------------------------

@app.before_request
def load_authenticated_user():
    if request.path.startswith("/static") or request.endpoint in ("login", "register"):
        return None
    username = session.get("username")
    if not username:
        return redirect(url_for("login"))
    user = _get_user(username)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    session["theme"] = user["theme"] or "solo"
    _bind_user_context(user)
    return None


@app.context_processor
def inject_globals():
    username = session.get("username")
    user = _get_user(username) if username else None
    has_personal_key = bool(user and user["groq_api_key"])
    has_any_key = has_personal_key or bool(os.environ.get("GROQ_API_KEY"))
    return dict(
        theme=session.get("theme", "solo"),
        current_user=username,
        has_api_key=has_any_key,
        has_personal_key=has_personal_key,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        user = _get_user(username)
        if not user or not check_password_hash(user["password_hash"], password):
            return render_template("login.html", error="Invalid username or password."), 401
        session["username"] = user["username"]
        session["theme"] = user["theme"] or "solo"
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.route("/register", methods=["POST"])
def register():
    username = (request.form.get("username") or "").strip().lower()
    password = request.form.get("password") or ""
    invite = (request.form.get("invite_code") or "").strip()
    expected_invite = os.environ.get("INVITE_CODE", "").strip()

    if expected_invite and invite != expected_invite:
        return render_template("login.html", error="Invalid invite code."), 403
    if not USERNAME_RE.match(username):
        return render_template("login.html", error="Username must be 3–20 chars (a-z, 0-9, _, -)."), 400
    if len(password) < 4:
        return render_template("login.html", error="Password must be at least 4 characters."), 400
    if _get_user(username):
        return render_template("login.html", error="Username already taken."), 400

    with _auth_conn() as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (username, generate_password_hash(password)),
        )

    user = _get_user(username)
    _bind_user_context(user)
    push_to_github(username)
    session["username"] = username
    return redirect(url_for("dashboard"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------
# APP ROUTES
# --------------------------------------------------

def _safe_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


import time
_LAST_PULL: dict[str, float] = {}


def pull_user_from_github(username: str):
    if not os.environ.get("GH_BACKUP_REPO") or not SYNC_DIR.exists():
        return
    now = time.time()
    if now - _LAST_PULL.get(username, 0.0) < 10.0:
        return
    with SYNC_LOCK:
        if time.time() - _LAST_PULL.get(username, 0.0) < 10.0:
            return
        subprocess.run(["git", "-C", str(SYNC_DIR), "pull", "--rebase"], check=False)
        remote_db = SYNC_DIR / "users" / f"{username}.db"
        local_db = RUNTIME_DIR / "users" / f"{username}.db"
        if remote_db.exists() and remote_db.stat().st_size > 0:
            for ext in ("-wal", "-shm"):
                sidecar = Path(str(local_db) + ext)
                if sidecar.exists():
                    sidecar.unlink()
            shutil.copy2(remote_db, local_db)
        _LAST_PULL[username] = time.time()


def _dashboard_context(message=None, error=None):
    if session.get('username'):
        pull_user_from_github(session['username'])
    today_events = show_today()
    stats = get_stats()
    timeline = get_timeline("week")
    total_events = sum(count for _, count in stats)
    today_count = len(today_events)
    top_category = stats[0][0] if stats else "—"
    top_category_count = stats[0][1] if stats else 0
    return dict(
        today_events=today_events,
        stats=stats,
        timeline=timeline,
        total_events=total_events,
        today_count=today_count,
        top_category=top_category,
        top_category_count=top_category_count,
        message=message,
        error=error,
    )


@app.route("/")
def home():
    return render_template("dash.html", **_dashboard_context())


@app.route("/dash")
@app.route("/dashboard")
def dashboard():
    return render_template("dash.html", **_dashboard_context())


@app.route("/add", methods=["POST"])
def add_quick_event():
    category = (request.form.get("category") or "").strip()
    value = (request.form.get("value") or "").strip()
    at = (request.form.get("at") or "").strip() or None
    tags_raw = (request.form.get("tags") or "").strip()
    files_raw = (request.form.get("files") or "").strip()
    remind = request.form.get("remind") == "on"
    relates_to = _safe_int(request.form.get("relates_to"))
    duration = _safe_int(request.form.get("duration"))
    priority = _safe_int(request.form.get("priority"), default=2)

    if not category or not value:
        return render_template("dash.html", **_dashboard_context(error="Category and value are required.")), 400

    tags = [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else None
    files = [f.strip() for f in files_raw.split(",") if f.strip()] if files_raw else None

    try:
        add_event(
            category=category,
            value=value,
            at=at,
            remind=remind,
            tags=tags,
            files=files,
            relates_to=relates_to,
            duration=duration,
            priority=priority,
        )
        push_to_github(session["username"])
        return render_template("dash.html", **_dashboard_context(message="Event added & synced."))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Could not add event: {e}")), 400


@app.route("/log", methods=["POST"])
def log_natural():
    text = (request.form.get("text") or "").strip()
    if not text:
        return render_template("dash.html", **_dashboard_context(error="Natural language text is required.")), 400
    try:
        saved = log_natural_events(text)
        push_to_github(session["username"])
        summary = "; ".join(f"{cat}: {val}" for cat, val, _tags in saved)
        return render_template("dash.html", **_dashboard_context(message=f"Logged {len(saved)} event(s): {summary}"))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Could not log events: {e}")), 400


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        chosen_theme = request.form.get("theme", "solo")
        api_key = (request.form.get("groq_api_key") or "").strip()
        username = session["username"]
        with _auth_conn() as conn:
            if api_key:
                conn.execute(
                    "UPDATE users SET theme = ?, groq_api_key = ? WHERE username = ?",
                    (chosen_theme, api_key, username),
                )
            else:
                conn.execute(
                    "UPDATE users SET theme = ? WHERE username = ?",
                    (chosen_theme, username),
                )
        session["theme"] = chosen_theme
        push_to_github()
        return redirect(url_for("settings"))
    return render_template("settings.html")


@app.route("/ai", methods=["GET", "POST"])
def ai_page():
    context = {
        "patterns": None,
        "reflection": None,
        "schedule_results": None,
        "message": None,
        "error": None,
    }

    if request.method == "POST":
        action = (request.form.get("action") or "").strip()
        try:
            if action == "patterns":
                context["patterns"] = compute_activity_patterns("week")
                context["message"] = "Weekly activity patterns computed."
            elif action == "reflect":
                period = (request.form.get("period") or "week").strip()
                if period not in ("week", "month"):
                    period = "week"
                patterns = compute_activity_patterns(period)
                context["patterns"] = patterns
                events = []
                for day, day_events in get_timeline(period).items():
                    for e in day_events:
                        events.append(f"- {day} [{e[2]}] {e[3]} (tags: {e[5] or 'none'})")
                events_text = "\n".join(events) if events else "No events logged."
                context["reflection"] = generate_reflection(
                    events_text,
                    period=period,
                    patterns_text=patterns.get("formatted_summary", ""),
                )
                context["message"] = f"{period.capitalize()} reflection generated."
            elif action == "schedule":
                context["schedule_results"] = auto_schedule_tasks()
                push_to_github(session["username"])
                context["message"] = "Auto-scheduling complete." if context["schedule_results"] else "No unscheduled tasks with durations found."
            else:
                context["error"] = "Unknown AI action."
        except Exception as e:
            context["error"] = f"AI action failed: {e}"

    return render_template("ai.html", **context)


@app.route("/progress")
def progress():
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    app.run(host="0.0.0.0", port=port, debug=False)
