import os
import subprocess
import sys
from pathlib import Path

from flask import Flask, redirect, render_template, request, session, url_for

base_dir = os.path.abspath(os.path.dirname(__file__))
sys.path.append(os.path.join(base_dir, ".."))
sys.path.append("/home/vicky-404/Desktop/Projects/SOZO")

from sozo.core.ai import generate_reflection
from sozo.core.database import backup_database, initialize_database
from sozo.core.kosmo import auto_schedule_tasks
from sozo.core.runtime import DB_PATH, SOZO_DIR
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


def pull_db_from_github():
    repo_url = os.environ.get("GH_BACKUP_REPO", "").strip()
    if not repo_url:
        return
    if not SYNC_DIR.exists():
        subprocess.run(["git", "clone", repo_url, str(SYNC_DIR)], check=False)
    else:
        subprocess.run(["git", "-C", str(SYNC_DIR), "pull", "--rebase"], check=False)
    remote_db = SYNC_DIR / "sozo.db"
    if remote_db.exists():
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        DB_PATH.write_bytes(remote_db.read_bytes())


def push_db_to_github():
    if not os.environ.get("GH_BACKUP_REPO") or not SYNC_DIR.exists():
        return
    backup_database(SYNC_DIR / "sozo.db")
    subprocess.run(["git", "-C", str(SYNC_DIR), "add", "sozo.db"], check=False)
    diff = subprocess.run(["git", "-C", str(SYNC_DIR), "diff", "--cached", "--quiet"], check=False)
    if diff.returncode == 0:
        return
    subprocess.run(
        [
            "git", "-C", str(SYNC_DIR),
            "-c", "user.name=Sozo Sync",
            "-c", "user.email=sync@sozo.local",
            "commit", "-m", "sync: update sozo.db",
        ],
        check=False,
    )
    subprocess.run(["git", "-C", str(SYNC_DIR), "push", "-u", "origin", "HEAD"], check=False)


pull_db_from_github()
initialize_database()


@app.before_request
def require_pin():
    pin = os.environ.get("SOULTRAK_PIN", "").strip()
    if not pin or request.path.startswith("/static"):
        return None
    if session.get("authed"):
        return None
    if request.form.get("pin") == pin or request.args.get("pin") == pin:
        session["authed"] = True
        return None
    return (
        """
        <!doctype html>
        <html><body style="background:#0a0a0a;color:#eee;font-family:monospace;display:grid;place-items:center;height:100vh;margin:0">
          <form method="POST" style="border:1px solid #552ce2;padding:2rem;border-radius:8px;background:#141414">
            <h3 style="margin-top:0;color:#00bfff">SoulTrak Locked</h3>
            <input type="password" name="pin" placeholder="Enter PIN" autofocus
                   style="padding:0.6rem;background:#0a0a0a;color:#fff;border:1px solid #552ce2;border-radius:4px">
            <button type="submit" style="padding:0.6rem 1rem;background:#552ce2;color:#fff;border:none;border-radius:4px;cursor:pointer">Unlock</button>
          </form>
        </body></html>
        """,
        401,
    )


@app.context_processor
def inject_theme():
    return dict(theme=session.get("theme", "solo"), has_api_key=bool(os.environ.get("GROQ_API_KEY")))


def _safe_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _dashboard_context(message=None, error=None):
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
        push_db_to_github()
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
        push_db_to_github()
        summary = "; ".join(f"{cat}: {val}" for cat, val, _tags in saved)
        return render_template("dash.html", **_dashboard_context(message=f"Logged {len(saved)} event(s): {summary}"))
    except Exception as e:
        return render_template("dash.html", **_dashboard_context(error=f"Could not log events: {e}")), 400


@app.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        session["theme"] = request.form.get("theme", "solo")
        api_key = (request.form.get("groq_api_key") or "").strip()
        if api_key:
            os.environ["GROQ_API_KEY"] = api_key
            SOZO_DIR.mkdir(parents=True, exist_ok=True)
            (SOZO_DIR / ".env").write_text(f"GROQ_API_KEY={api_key}\n", encoding="utf-8")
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
                push_db_to_github()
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
