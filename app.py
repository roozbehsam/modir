import hmac
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta

from flask import Flask, abort, g, jsonify, redirect, request, session

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "data", "modir.db"))

app = Flask(__name__, static_folder="static", static_url_path="")

# ---- auth -------------------------------------------------------------------
# Single-user login: just a password, from MODIR_PASSWORD (required).
PASSWORD = os.environ.get("MODIR_PASSWORD", "")
if not PASSWORD:
    raise SystemExit("MODIR_PASSWORD is not set — refusing to start without a login password.")


def secret_key():
    """SECRET_KEY from the environment, else a random key kept next to the database so logins survive restarts."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(os.path.dirname(DB_PATH) or ".", "secret_key")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app.config.update(
    SECRET_KEY=secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SECURE_COOKIES", "") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

PUBLIC_PATHS = {"/login", "/login.html", "/style.css", "/favicon.svg"}


@app.before_request
def require_login():
    if request.path in PUBLIC_PATHS or session.get("logged_in"):
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="login required"), 401
    return redirect("/login")


@app.get("/login")
def login_page():
    if session.get("logged_in"):
        return redirect("/")
    return app.send_static_file("login.html")


@app.post("/login")
def login():
    pw = request.form.get("password", "")
    if not hmac.compare_digest(pw.encode(), PASSWORD.encode()):
        time.sleep(1)  # slow down guessing
        return redirect("/login?error=1")
    session.clear()
    session["logged_in"] = True
    session.permanent = bool(request.form.get("remember"))
    return redirect("/")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    status      TEXT    NOT NULL DEFAULT 'open',   -- open | blocked | paused | closed
    priority    INTEGER NOT NULL DEFAULT 2,        -- 1 (top) | 2 (high)
    color       TEXT    NOT NULL DEFAULT '#6366f1',
    type        TEXT    NOT NULL DEFAULT 'project', -- project | task
    deadline    TEXT,                              -- optional, tasks only: local 'YYYY-MM-DDTHH:MM'
    created_at  TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL,                  -- todo | action | blocker
    title       TEXT    NOT NULL,
    note        TEXT    NOT NULL DEFAULT '',
    at          TEXT    NOT NULL,                  -- local time 'YYYY-MM-DDTHH:MM' (editable)
    created_at  TEXT    NOT NULL,
    position    REAL,                              -- todo order within a project (lowest = next)
    deadline    TEXT                               -- optional, todos only: local 'YYYY-MM-DDTHH:MM'
);
CREATE INDEX IF NOT EXISTS idx_entries_project ON entries(project_id, kind, at);
"""

STATUSES = {"open", "blocked", "paused", "closed"}
KINDS = {"todo", "action", "blocker"}
TYPES = {"project", "task"}


def now():
    return datetime.now().strftime("%Y-%m-%dT%H:%M")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
        if "type" not in cols:  # migrate databases created before tasks existed
            conn.execute("ALTER TABLE projects ADD COLUMN type TEXT NOT NULL DEFAULT 'project'")
        if "position" not in {r[1] for r in conn.execute("PRAGMA table_info(entries)")}:
            # Todos got a manual order; seed it from the old implicit order (oldest first).
            conn.execute("ALTER TABLE entries ADD COLUMN position REAL")
            conn.execute(
                """UPDATE entries SET position = (
                     SELECT COUNT(*) FROM entries e2
                     WHERE e2.project_id = entries.project_id AND e2.kind = 'todo'
                       AND (e2.at < entries.at OR (e2.at = entries.at AND e2.id < entries.id)))
                   WHERE kind = 'todo'"""
            )
        for table in ("projects", "entries"):
            if "deadline" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN deadline TEXT")
        # One-time migration: 'done' was renamed to 'closed', and closing a task used to log a
        # "Done: <name>" / "Closed: <name>" action. Closing is no longer logged, so drop those.
        conn.execute("UPDATE projects SET priority = 2 WHERE priority > 2")  # P3/P4 were folded into P2
        if conn.execute("UPDATE projects SET status = 'closed' WHERE status = 'done'").rowcount:
            conn.execute(
                """DELETE FROM entries
                   WHERE kind = 'action' AND (title LIKE 'Done: %' OR title LIKE 'Closed: %')
                     AND project_id IN (SELECT id FROM projects WHERE type = 'task')"""
            )


def clean(data, allowed):
    out = {k: v for k, v in (data or {}).items() if k in allowed}
    if "status" in out and out["status"] not in STATUSES:
        abort(400, "bad status")
    if "type" in out and out["type"] not in TYPES:
        abort(400, "bad type")
    if "kind" in out and out["kind"] not in KINDS:
        abort(400, "bad kind")
    if "priority" in out:
        out["priority"] = min(2, max(1, int(out["priority"])))
    if "deadline" in out:
        d = str(out["deadline"] or "").strip()[:16]
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%dT%H:%M")
            except ValueError:
                abort(400, "bad deadline")
        out["deadline"] = d or None
    for key in ("name", "title"):
        if key in out:
            out[key] = str(out[key]).strip()
            if not out[key]:
                abort(400, f"{key} required")
    return out


def sync_blocked(pid):
    """A project with open blockers is 'blocked'; once the last one is gone it goes back to 'open'."""
    n = db().execute(
        "SELECT COUNT(*) FROM entries WHERE project_id = ? AND kind = 'blocker'", [pid]
    ).fetchone()[0]
    if n:
        db().execute("UPDATE projects SET status = 'blocked' WHERE id = ?", [pid])
    else:
        db().execute("UPDATE projects SET status = 'open' WHERE id = ? AND status = 'blocked'", [pid])
    db().commit()


def update_row(table, row_id, fields):
    if fields:
        cols = ", ".join(f"{k} = ?" for k in fields)
        cur = db().execute(f"UPDATE {table} SET {cols} WHERE id = ?", [*fields.values(), row_id])
        if cur.rowcount == 0:
            abort(404)
        db().commit()
    row = db().execute(f"SELECT * FROM {table} WHERE id = ?", [row_id]).fetchone()
    if row is None:
        abort(404)
    return dict(row)


@app.get("/")
def index():
    return app.send_static_file("index.html")


# ---- projects ---------------------------------------------------------------

PROJECT_FIELDS = {"name", "description", "status", "priority", "color", "type", "deadline"}


@app.get("/api/projects")
def list_projects():
    rows = db().execute(
        """
        SELECT p.*,
          (SELECT COUNT(*) FROM entries e WHERE e.project_id = p.id AND e.kind = 'todo')   AS todos,
          (SELECT COUNT(*) FROM entries e WHERE e.project_id = p.id AND e.kind = 'action') AS actions,
          (SELECT COUNT(*) FROM entries e WHERE e.project_id = p.id AND e.kind = 'blocker') AS blockers,
          (SELECT MAX(at)  FROM entries e WHERE e.project_id = p.id AND e.kind = 'action') AS last_at,
          (SELECT title FROM entries e WHERE e.project_id = p.id AND e.kind = 'blocker'
             ORDER BY e.at, e.id LIMIT 1)                                                   AS first_blocker,
          (SELECT title FROM entries e WHERE e.project_id = p.id AND e.kind = 'todo'
             ORDER BY e.position, e.at, e.id LIMIT 1)                                       AS next_todo
        FROM projects p
        ORDER BY CASE p.status WHEN 'open' THEN 0 WHEN 'blocked' THEN 1 WHEN 'paused' THEN 2 ELSE 3 END,
                 p.priority, last_at DESC, p.id DESC
        """
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/projects")
def create_project():
    data = clean(request.json, PROJECT_FIELDS)
    if "name" not in data:
        abort(400, "name required")
    data["created_at"] = now()
    cols = ", ".join(data)
    cur = db().execute(
        f"INSERT INTO projects ({cols}) VALUES ({', '.join('?' * len(data))})", list(data.values())
    )
    db().commit()
    return jsonify(update_row("projects", cur.lastrowid, {})), 201


@app.patch("/api/projects/<int:pid>")
def patch_project(pid):
    return jsonify(update_row("projects", pid, clean(request.json, PROJECT_FIELDS)))


@app.delete("/api/projects/<int:pid>")
def delete_project(pid):
    db().execute("DELETE FROM projects WHERE id = ?", [pid])
    db().commit()
    return "", 204


# ---- entries (todos + actions) ---------------------------------------------

ENTRY_FIELDS = {"kind", "title", "note", "at", "deadline"}


@app.get("/api/projects/<int:pid>/entries")
def list_entries(pid):
    rows = db().execute(
        "SELECT * FROM entries WHERE project_id = ? ORDER BY at DESC, id DESC", [pid]
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/projects/<int:pid>/entries")
def create_entry(pid):
    data = clean(request.json, ENTRY_FIELDS)
    if "title" not in data:
        abort(400, "title required")
    data.setdefault("kind", "action")
    data.setdefault("at", now())
    data["project_id"] = pid
    data["created_at"] = now()
    if data["kind"] == "todo":
        data["position"] = top_position(pid)
    cols = ", ".join(data)
    cur = db().execute(
        f"INSERT INTO entries ({cols}) VALUES ({', '.join('?' * len(data))})", list(data.values())
    )
    db().commit()
    if data["kind"] == "blocker":
        sync_blocked(pid)
    return jsonify(update_row("entries", cur.lastrowid, {})), 201


def top_position(pid):
    """Position that puts a todo at the top of its project's list (the card's next todo)."""
    low = db().execute(
        "SELECT MIN(position) FROM entries WHERE project_id = ? AND kind = 'todo'", [pid]
    ).fetchone()[0]
    return 0 if low is None else low - 1


@app.put("/api/projects/<int:pid>/todo-order")
def reorder_todos(pid):
    ids = [int(i) for i in (request.json or {}).get("ids", [])]
    db().executemany(
        "UPDATE entries SET position = ? WHERE id = ? AND project_id = ? AND kind = 'todo'",
        [(n, eid, pid) for n, eid in enumerate(ids)],
    )
    db().commit()
    return "", 204


@app.patch("/api/entries/<int:eid>")
def patch_entry(eid):
    old = db().execute("SELECT project_id, kind FROM entries WHERE id = ?", [eid]).fetchone()
    if old is None:
        abort(404)
    fields = clean(request.json, ENTRY_FIELDS)
    if fields.get("kind") == "todo" and old["kind"] != "todo":
        fields["position"] = top_position(old["project_id"])  # e.g. an action moved back to todo
    row = update_row("entries", eid, fields)
    if "blocker" in (old["kind"], row["kind"]):
        sync_blocked(old["project_id"])
    return jsonify(row)


@app.delete("/api/entries/<int:eid>")
def delete_entry(eid):
    old = db().execute("SELECT project_id, kind FROM entries WHERE id = ?", [eid]).fetchone()
    db().execute("DELETE FROM entries WHERE id = ?", [eid])
    db().commit()
    if old and old["kind"] == "blocker":
        sync_blocked(old["project_id"])
    return "", 204


# ---- cross-project open todos ----------------------------------------------

@app.get("/api/todos")
def open_todos():
    rows = db().execute(
        """
        SELECT e.id, e.project_id, e.title, e.note, e.created_at, e.deadline, p.name AS project, p.color
        FROM entries e JOIN projects p ON p.id = e.project_id
        WHERE e.kind = 'todo' AND p.status != 'closed'
        ORDER BY e.created_at DESC, e.id DESC
        """
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---- cross-project timeline -------------------------------------------------

@app.get("/api/timeline")
def timeline():
    since = request.args.get("from", "0000")
    rows = db().execute(
        """
        SELECT e.id, e.project_id, e.title, e.note, e.at, p.name AS project, p.color
        FROM entries e JOIN projects p ON p.id = e.project_id
        WHERE e.kind = 'action' AND e.at >= ?
        ORDER BY e.at
        """,
        [since],
    ).fetchall()
    return jsonify([dict(r) for r in rows])


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 3000)), debug=True)
