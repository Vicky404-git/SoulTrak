import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

base_dir = os.path.abspath(os.path.dirname(__file__))
sys.path.append(os.path.join(base_dir, ".."))
sys.path.append(os.environ.get("SOZO_ROOT", "/home/vicky-404/Desktop/Projects/SOZO"))

import sozo.core.ai as sozo_ai
import sozo.core.database as sozo_db
import sozo.core.kosmo as sozo_kosmo
import sozo.core.repos as sozo_repos
import sozo.core.runtime as sozo_runtime
import sozo.core.services as sozo_services
from sozo.cli.utils import export_mermaid_graph
from sozo.core.ai import generate_reflection
from sozo.core.database import backup_database, initialize_database
from sozo.core.kosmo import KosmoEngine, auto_schedule_tasks
from sozo.core.services import (
    add_event,
    build_concept,
    build_knowledge_graph,
    compute_activity_patterns,
    create_note,
    edit_event as sozo_edit_event,
    export_to_md,
    get_file_history,
    get_standup_events,
    get_stats,
    get_timeline,
    list_events,
    log_natural_events,
    remove_event,
    search_events,
    search_vault,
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
active_vault_var: ContextVar[Path] = ContextVar(
    "active_vault_var", default=RUNTIME_DIR / "users" / "default" / "vault"
)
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


def _apply_tenant_vault(vault_path: Path):
    active_vault_var.set(vault_path)
    sozo_runtime.VAULT_PATH = vault_path
    sozo_services.VAULT_PATH = vault_path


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


def _user_db(username: str) -> Path:
    return RUNTIME_DIR / "users" / f"{username}.db"


def _user_vault(username: str) -> Path:
    return RUNTIME_DIR / "users" / username / "vault"


def _sync_vault(src: Path, dst: Path):
    if not src.exists():
        return
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))


def _sync_user_vaults(remote_users: Path):
    if not remote_users.exists():
        return
    for entry in remote_users.iterdir():
        if entry.is_dir():
            _sync_vault(entry / "vault", RUNTIME_DIR / "users" / entry.name / "vault")


def _sync_pull():
    subprocess.run(["git", "-C", str(SYNC_DIR), "reset", "--hard", "HEAD"], check=False, capture_output=True)
    subprocess.run(["git", "-C", str(SYNC_DIR), "pull", "--rebase"], check=False, capture_output=True)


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
            _sync_pull()

        remote_auth = SYNC_DIR / "auth.db"
        if remote_auth.exists():
            shutil.copy2(remote_auth, AUTH_DB_PATH)

        remote_users = SYNC_DIR / "users"
        if remote_users.exists():
            for db_file in remote_users.glob("*.db"):
                shutil.copy2(db_file, RUNTIME_DIR / "users" / db_file.name)
            _sync_user_vaults(remote_users)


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
        _sync_pull()
        remote_db = SYNC_DIR / "users" / f"{username}.db"
        local_db = _user_db(username)
        if remote_db.exists() and remote_db.stat().st_size > 0:
            for ext in ("-wal", "-shm"):
                sidecar = Path(str(local_db) + ext)
                if sidecar.exists():
                    sidecar.unlink()
            shutil.copy2(remote_db, local_db)
        _sync_vault(SYNC_DIR / "users" / username / "vault", _user_vault(username))
        _LAST_PULL[username] = time.time()


def push_to_github(username: str | None = None):
    if not os.environ.get("GH_BACKUP_REPO") or not SYNC_DIR.exists():
        return
    with SYNC_LOCK:
        (SYNC_DIR / "users").mkdir(parents=True, exist_ok=True)

        if AUTH_DB_PATH.exists():
            shutil.copy2(AUTH_DB_PATH, SYNC_DIR / "auth.db")
            subprocess.run(["git", "-C", str(SYNC_DIR), "add", "auth.db"], check=False)

        if username:
            user_runtime_db = _user_db(username)
            if user_runtime_db.exists():
                token = active_db_var.set(user_runtime_db)
                try:
                    backup_database(SYNC_DIR / "users" / f"{username}.db")
                finally:
                    active_db_var.reset(token)
                subprocess.run(["git", "-C", str(SYNC_DIR), "add", f"users/{username}.db"], check=False)

            _sync_vault(_user_vault(username), SYNC_DIR / "users" / username / "vault")
            subprocess.run(["git", "-C", str(SYNC_DIR), "add", f"users/{username}/vault"], check=False)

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
        _sync_pull()
        subprocess.run(["git", "-C", str(SYNC_DIR), "push", "-u", "origin", "HEAD"], check=False)


pull_all_from_github()
init_auth_db()


def _get_user(username: str):
    with _auth_conn() as conn:
        return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def _bind_user_context(user_row):
    username = user_row["username"]
    user_db = _user_db(username)
    user_vault = _user_vault(username)
    user_vault.mkdir(parents=True, exist_ok=True)

    legacy_db = SYNC_DIR / "sozo.db"
    if not user_db.exists() and legacy_db.exists():
        shutil.copy2(legacy_db, user_db)

    active_db_var.set(user_db)
    _apply_tenant_vault(user_vault)
    active_groq_key_var.set(user_row["groq_api_key"] or "")
    initialize_database()
    pull_user_from_github(username)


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
# DASHBOARD HELPERS
# --------------------------------------------------

def _safe_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _split_csv(value):
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _filtered_events(period: str, q: str, tag: str, file_ref: str):
    grouped = get_timeline(period, tag=tag or None)
    rows = [e for day in sorted(grouped, reverse=True) for e in grouped[day]]
    if q:
        matches = {e[0] for e in search_events(q)}
        rows = [e for e in rows if e[0] in matches]
    if file_ref:
        matches = {e[0] for e in get_file_history(file_ref)}
        rows = [e for e in rows if e[0] in matches]
    return rows


def _standup_summary():
    grouped = defaultdict(list)
    for e in get_standup_events():
        primary = (e[5] or "").split(",")[0].strip() or e[2]
        grouped[primary].append(e[3])
    return dict(grouped)


def _kosmo_context():
    now_iso = datetime.now().isoformat()
    due_reminders = []
    scheduled_slots = []
    for e in list_events():
        full = sozo_repos.fetch_event_by_id(e[0])
        if not full:
            continue
        event_id, timestamp, category, value, remind, _tags, _files, _rel, duration, _deadline, _priority, scheduled_start = full
        if remind and timestamp <= now_iso:
            due_reminders.append((event_id, timestamp, category, value))
        if scheduled_start:
            scheduled_slots.append((event_id, scheduled_start, category, value, duration))
    scheduled_slots.sort(key=lambda row: row[1])
    return dict(
        due_reminders=due_reminders,
        scheduled_slots=scheduled_slots,
        start_hour=sozo_kosmo.START_HOUR,
        end_hour=sozo_kosmo.END_HOUR,
    )


def _dashboard_context(message=None, error=None):
    period = request.args.get("period", "week")
    if period not in ("week", "month"):
        period = "week"
    q = (request.args.get("q") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    file_ref = (request.args.get("file") or "").strip()

    today_events = show_today()
    stats = get_stats()
    events = _filtered_events(period, q, tag, file_ref)
    total_events = sum(count for _, count in stats)
    return dict(
        today_events=today_events,
        events=events,
        stats=stats,
        period=period,
        q=q,
        tag=tag,
        file_ref=file_ref,
        total_events=total_events,
        today_count=len(today_events),
        top_category=stats[0][0] if stats else "—",
        top_category_count=stats[0][1] if stats else 0,
        standup=_standup_summary(),
        kosmo=_kosmo_context(),
        message=message,
        error=error,
    )


# --------------------------------------------------
# DASHBOARD ROUTES
# --------------------------------------------------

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
    remind = request.form.get("remind") == "on"
    relates_to = _safe_int(request.form.get("relates_to"))
    duration = _safe_int(request.form.get("duration"))
    priority = _safe_int(request.form.get("priority"), default=2)

    if not category or not value:
        return render_template("dash.html", **_dashboard_context(error="Category and value are required.")), 400

    try:
        add_event(
            category=category,
            value=value,
            at=at,
            remind=remind,
            tags=_split_csv(request.form.get("tags")),
            files=_split_csv(request.form.get("files")),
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


@app.route("/edit/<int:event_id>", methods=["POST"])
def edit_event_route(event_id):
    try:
        sozo_edit_event(
            event_id,
            category=(request.form.get("category") or "").strip() or None,
            value=(request.form.get("value") or "").strip() or None,
            tags=_split_csv(request.form.get("tags")),
            files=_split_csv(request.form.get("files")),
            relates_to=_safe_int(request.form.get("relates_to")),
            duration=_safe_int(request.form.get("duration")),
            deadline=(request.form.get("deadline") or "").strip() or None,
            priority=_safe_int(request.form.get("priority")),
        )
        push_to_github(session["username"])
        return render_template("dash.html", **_dashboard_context(message=f"Event #{event_id} updated & synced."))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Could not edit event: {e}")), 400


@app.route("/delete/<int:event_id>", methods=["POST"])
def delete_event_route(event_id):
    try:
        remove_event(event_id)
        push_to_github(session["username"])
        return render_template("dash.html", **_dashboard_context(message=f"Event #{event_id} deleted & synced."))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Could not delete event: {e}")), 400


@app.route("/kosmo/check", methods=["POST"])
def kosmo_check():
    try:
        KosmoEngine().check_due_events()
        push_to_github(session["username"])
        return render_template("dash.html", **_dashboard_context(message="Kosmo reminder check complete."))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Kosmo check failed: {e}")), 500


@app.route("/export")
def export_markdown():
    tag = (request.args.get("tag") or "").strip() or None
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "timeline.md"
        export_to_md(tag=tag, filename=str(out_path))
        content = out_path.read_text(encoding="utf-8") if out_path.exists() else ""
    return Response(
        content,
        mimetype="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="timeline.md"'},
    )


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
        "reflection_path": None,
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
                grouped = get_timeline(period)
                events_text = "\n".join(
                    f"- {day} [{e[2]}] {e[3]} (tags: {e[5] or 'none'})"
                    for day, day_events in grouped.items()
                    for e in day_events
                ) or "No events logged."
                reflection_md = generate_reflection(
                    events_text,
                    period=period,
                    patterns_text=patterns.get("formatted_summary", ""),
                )
                context["reflection"] = reflection_md
                if request.form.get("save_note") == "on" and grouped:
                    title = f"{period.capitalize()}ly Reflection {datetime.now().strftime('%b %d')}"
                    filepath, _tags = create_note(title, "reflection", ["review", "reflection"], reflection_md)
                    context["reflection_path"] = _vault_relpath(filepath)
                    push_to_github(session["username"])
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


# --------------------------------------------------
# VAULT, KNOWLEDGE & GRAPH ROUTES
# --------------------------------------------------

def _vault_root() -> Path:
    return active_vault_var.get()


def _vault_relpath(path: Path) -> str:
    try:
        return path.resolve().relative_to(_vault_root().resolve()).as_posix()
    except ValueError:
        return path.name


def _resolve_vault_path(rel: str) -> Path | None:
    vault = _vault_root().resolve()
    target = (vault / rel).resolve()
    try:
        target.relative_to(vault)
    except ValueError:
        return None
    return target


def _list_notes():
    vault = _vault_root()
    notes = []
    for path in sorted(vault.rglob("*.md"), reverse=True):
        parts = path.stem.split("-", 1)
        if len(parts) == 2 and parts[0].isdigit():
            title = parts[1].replace("-", " ").title()
        else:
            title = path.stem.replace("-", " ").title()
        notes.append(dict(rel=_vault_relpath(path), title=title, folder=path.parent.name))
    return notes


def _mermaid_from_graph(graph_data: dict) -> str:
    if not graph_data:
        return ""
    with tempfile.TemporaryDirectory() as tmpdir:
        out = Path(tmpdir) / "graph.md"
        export_mermaid_graph(graph_data, filename=str(out))
        lines = out.read_text(encoding="utf-8").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().startswith("```mermaid")), 0)
    end = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip().startswith("```")), len(lines))
    return "\n".join(lines[start + 1:end]).strip()


def _mermaid_from_lineage(lineage_id: int) -> tuple[str, tuple | None]:
    rows = list_events()
    by_id = {e[0]: e for e in rows}
    children = defaultdict(list)
    for e in rows:
        if e[7] is not None:
            children[e[7]].append(e)

    root = by_id.get(lineage_id)
    if not root:
        return "", None

    def label(e):
        safe = re.sub(r'["\[\]{}<>]', " ", f"#{e[0]} {e[2]}: {e[3]}")
        return f'e{e[0]}["{safe}"]'

    lines = ["graph TD;"]
    seen = set()

    def walk(event_id):
        if event_id in seen:
            return
        seen.add(event_id)
        parent = by_id.get(event_id)
        if parent is None:
            return
        for child in children.get(event_id, []):
            lines.append(f"    {label(parent)} --> {label(child)}")
            walk(child[0])

    walk(lineage_id)
    return "\n".join(lines), root


@app.route("/vault")
def vault_page():
    note_rel = (request.args.get("note") or "").strip()
    brain_query = (request.args.get("brain") or "").strip()
    concept_query = (request.args.get("concept") or "").strip()
    show_graph = request.args.get("graph") in ("1", "true", "on")
    lineage_raw = (request.args.get("lineage") or "").strip()
    lineage_id = _safe_int(lineage_raw)

    note_content = None
    note_path = None
    if note_rel:
        resolved = _resolve_vault_path(note_rel)
        if resolved and resolved.is_file():
            note_path = _vault_relpath(resolved)
            note_content = resolved.read_text(encoding="utf-8")

    brain_results = sorted(search_vault(brain_query).items()) if brain_query else []
    concept = build_concept(concept_query) if concept_query else None

    mermaid_graph = ""
    lineage_root = None
    if lineage_id is not None:
        mermaid_graph, lineage_root = _mermaid_from_lineage(lineage_id)
    elif show_graph:
        mermaid_graph = _mermaid_from_graph(build_knowledge_graph())

    return render_template(
        "vault.html",
        notes=_list_notes(),
        note_path=note_path,
        note_content=note_content,
        brain_query=brain_query,
        brain_results=brain_results,
        concept_query=concept_query,
        concept=concept,
        show_graph=show_graph,
        lineage_id=lineage_id,
        lineage_root=lineage_root,
        mermaid_graph=mermaid_graph,
    )


@app.route("/vault/save", methods=["POST"])
def vault_save():
    path = (request.form.get("path") or "").strip()
    title = (request.form.get("title") or "").strip()
    category = (request.form.get("category") or "").strip() or "journal"
    content = request.form.get("content") or ""
    tags = _split_csv(request.form.get("tags"))

    try:
        if path:
            resolved = _resolve_vault_path(path)
            if not resolved or not resolved.is_file():
                return render_template("vault.html", notes=_list_notes(), error="Note not found."), 404
            resolved.write_text(content, encoding="utf-8")
            saved_rel = _vault_relpath(resolved)
        else:
            if not title:
                return render_template("vault.html", notes=_list_notes(), error="Title is required."), 400
            filepath, _final_tags = create_note(title, category, tags, content)
            saved_rel = _vault_relpath(filepath)
        push_to_github(session["username"])
        return redirect(url_for("vault_page", note=saved_rel))
    except Exception as e:
        return render_template("vault.html", notes=_list_notes(), error=f"Could not save note: {e}"), 400


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    app.run(host="0.0.0.0", port=port, debug=False)
