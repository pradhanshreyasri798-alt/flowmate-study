from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent


def _resolve_db_path() -> Path:
    custom_path = os.environ.get("FLOWMATE_DB_PATH")
    if custom_path:
        return Path(custom_path)
    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME") or not os.access(BASE_DIR, os.W_OK):
        return Path(tempfile.gettempdir()) / "flowmate.db"
    return BASE_DIR / "flowmate.db"


DB_PATH = _resolve_db_path()
INDEX_PATH = BASE_DIR / "index.html"
SESSION_COOKIE_NAME = "flowmate_session"
SESSION_TTL_DAYS = 7
PBKDF2_ITERATIONS = 200_000
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_PATH: Path | None = None


class AutomateRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Raw messy text to automate into tasks")


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32, description="Account username")
    password: str = Field(..., min_length=4, max_length=128, description="Account password")


def _open_raw_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    global _INITIALIZED_DB_PATH
    with _DB_INIT_LOCK:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _open_raw_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    automation_action TEXT NOT NULL,
                    automation_preview TEXT NOT NULL DEFAULT '',
                    minutes_saved INTEGER NOT NULL,
                    category TEXT NOT NULL DEFAULT 'Workflow',
                    completed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "user_id" not in columns:
                conn.execute("ALTER TABLE tasks ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
            if "automation_preview" not in columns:
                conn.execute("ALTER TABLE tasks ADD COLUMN automation_preview TEXT NOT NULL DEFAULT ''")
            conn.commit()
        _INITIALIZED_DB_PATH = DB_PATH


def get_connection() -> sqlite3.Connection:
    if _INITIALIZED_DB_PATH != DB_PATH:
        init_db()
    return _open_raw_connection()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="FlowMate API", version="1.0.0", lifespan=lifespan)

GREETING_OR_NOISE_RE = re.compile(
    r"^(hi|hello|hey|dear\s+\w+|thanks|thank you|best|regards|cheers|sincerely|"
    r"sent from my|subject:|from:|to:|cc:|meeting notes|notes:|agenda:|"
    r"rules to follow|here is the text|i am going to paste).*$",
    re.IGNORECASE,
)

PLACEHOLDER_RE = re.compile(r"^[\[\(<].*[\]\)>]$")

ACTION_VERB_RE = re.compile(
    r"\b(reply|respond|send|email|schedule|book|invite|meet|prepare|create|write|draft|"
    r"summarize|submit|approve|sign|pay|renew|fix|resolve|debug|deploy|test|review|"
    r"clean|archive|organize|sort|unsubscribe|follow\s*up|check|update|share|call|"
    r"reach\s*out|list|analyze|build|upload|verify|confirm|set|remind|add|file)\b",
    re.IGNORECASE,
)

PREFIX_STRIP_RE = re.compile(
    r"^(?:[-*•▪◦]+|\d+[.)]|\[[ xX]?\]|"
    r"(?:todo|action\s*item|task|note|fyi|reminder)\s*[:\-]|"
    r"(?:please|kindly|can you|could you|we need to|need to|remember to|don't forget to|make sure to)\s+)",
    re.IGNORECASE,
)

PRIORITY_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "High",
        (
            "urgent",
            "asap",
            "immediately",
            "today",
            "eod",
            "deadline",
            "critical",
            "blocker",
            "outage",
            "crash",
            "production",
            "bug",
            "hotfix",
            "security",
            "overdue",
            "client",
            "investor",
            "ceo",
            "demo",
            "pitch",
            "invoice",
            "escalation",
            "broken",
        ),
    ),
    (
        "Low",
        (
            "later",
            "someday",
            "clean up",
            "cleanup",
            "organize",
            "archive",
            "read",
            "bookmark",
            "research",
            "explore",
            "minor",
            "optional",
            "backlog",
            "batch",
            "unsubscribe",
            "sort",
            "tidy",
        ),
    ),
    (
        "Medium",
        (
            "meeting",
            "schedule",
            "call",
            "sync",
            "review",
            "reply",
            "email",
            "respond",
            "follow up",
            "follow-up",
            "prepare",
            "update",
            "report",
            "send",
            "share",
            "deck",
            "slides",
            "draft",
            "check",
            "test",
            "deploy",
            "tomorrow",
            "week",
            "proposal",
            "summary",
            "ticket",
            "pr",
        ),
    ),
]

AUTOMATION_RULES: list[tuple[tuple[str, ...], str, int, str]] = [
    (
        ("reply", "email", "respond", "follow up", "follow-up", "inbox", "slack", "dm", "message", "reach out"),
        "Auto-draft reply",
        14,
        "Comms",
    ),
    (
        ("schedule", "meeting", "calendar", "call", "sync", "zoom", "book", "invite", "1:1", "standup", "demo"),
        "Add to calendar",
        12,
        "Scheduling",
    ),
    (
        ("summary", "summarize", "notes", "report", "deck", "slides", "doc", "document", "proposal", "draft", "write", "recap"),
        "Generate AI draft",
        22,
        "Docs",
    ),
    (
        ("invoice", "expense", "receipt", "billing", "form", "onboarding", "payroll", "contract", "sign", "approve"),
        "Auto-fill & route",
        16,
        "Admin",
    ),
    (
        ("bug", "fix", "hotfix", "pr", "pull request", "review", "deploy", "ticket", "jira", "issue", "test", "error", "crash"),
        "Create tracked ticket",
        18,
        "Engineering",
    ),
    (
        ("remind", "deadline", "submit", "renew", "pay", "due", "eod", "asap", "urgent"),
        "Set smart reminder",
        9,
        "Focus",
    ),
    (
        ("clean", "archive", "organize", "sort", "unsubscribe", "file", "backup", "research", "read", "batch"),
        "Batch process",
        11,
        "Cleanup",
    ),
]


def _clean_task_fragment(fragment: str) -> str:
    text = fragment.strip()
    while True:
        stripped = PREFIX_STRIP_RE.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n-–—")
    if not text:
        return ""
    # Capitalize first character without altering existing acronyms
    return text[0].upper() + text[1:]


def _is_non_task_line(text: str) -> bool:
    stripped = text.strip()
    if not stripped or len(stripped) < 4:
        return True
    if stripped.endswith(":"):
        return True
    if PLACEHOLDER_RE.match(stripped):
        return True
    if GREETING_OR_NOISE_RE.match(stripped) and (stripped.endswith(":") or len(stripped.split()) <= 14):
        return True
    words = stripped.split()
    if len(words) <= 4 and not ACTION_VERB_RE.search(stripped):
        return True
    return False


def _split_raw_text(raw_text: str) -> list[str]:
    candidates: list[str] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if _is_non_task_line(line):
            continue

        # Split lines containing explicit sentence boundaries or semicolon-separated items
        parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|;\s+", line)
        for part in parts:
            cleaned = _clean_task_fragment(part)
            if _is_non_task_line(cleaned):
                continue
            candidates.append(cleaned)

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique_tasks: list[str] = []
    for item in candidates:
        key = item.lower().rstrip(".!")
        if key not in seen:
            seen.add(key)
            unique_tasks.append(item)
    return unique_tasks


def _build_automation_preview(title: str, action: str, priority: str) -> str:
    clean_topic = re.sub(r"^(?:urgent|asap|later this week)\s*[:\-]\s*", "", title, flags=re.IGNORECASE).strip()
    if action == "Auto-draft reply":
        return (
            f"Draft Reply:\n"
            f"\"Hi — thanks for the update. I'm handling '{clean_topic}' now "
            f"({priority} priority) and will share a confirmation shortly.\""
        )
    if action == "Add to calendar":
        return (
            f"Calendar Event Proposal:\n"
            f"• Title: {clean_topic}\n"
            f"• Duration: 30 mins • Reminder: 15 mins prior"
        )
    if action == "Generate AI draft":
        return (
            f"Generated Outline:\n"
            f"1. Key context & goals for {clean_topic}\n"
            f"2. Decisions, owners & timeline\n"
            f"3. Next steps for sign-off"
        )
    if action == "Auto-fill & route":
        return (
            f"Approval & Routing Packet:\n"
            f"• Workflow: {clean_topic}\n"
            f"• Pre-fill metadata & route to finance/ops reviewer ({priority} queue)"
        )
    if action == "Create tracked ticket":
        return (
            f"Tracked Ticket Template:\n"
            f"• Summary: {clean_topic}\n"
            f"• Severity: {priority} • Auto-attach logs & verification checklist"
        )
    if action == "Set smart reminder":
        return (
            f"Smart Reminder Armed:\n"
            f"• Alert for: {clean_topic}\n"
            f"• Cadence: {priority}-priority nudge before deadline"
        )
    if action == "Batch process":
        return (
            f"Batch Cleanup Rule:\n"
            f"• Target: {clean_topic}\n"
            f"• Action: Group low-friction items into a single 10-min cleanup pass"
        )
    return (
        f"Automated Checklist:\n"
        f"• Action: {clean_topic}\n"
        f"• Priority: {priority} • Ready for 1-click execution"
    )


def _classify_task(task_text: str) -> tuple[str, str, int, str]:
    lowered = task_text.lower()

    priority = "Medium"
    for level, keywords in PRIORITY_RULES:
        if any(re.search(rf"\b{re.escape(kw)}\b", lowered) for kw in keywords):
            priority = level
            break

    action = "Queue workflow bot"
    minutes_saved = 10
    category = "Workflow"
    for keywords, rule_action, base_minutes, rule_category in AUTOMATION_RULES:
        if any(re.search(rf"\b{re.escape(kw)}\b", lowered) for kw in keywords):
            action = rule_action
            minutes_saved = base_minutes
            category = rule_category
            break

    if priority == "High":
        minutes_saved += 4
    elif priority == "Low" and minutes_saved > 8:
        minutes_saved -= 2

    if len(task_text.split()) >= 11:
        minutes_saved += 3

    return priority, action, max(5, min(minutes_saved, 35)), category


def parse_messy_notes(raw_text: str) -> list[dict[str, Any]]:
    fragments = _split_raw_text(raw_text)
    extracted: list[dict[str, Any]] = []
    for fragment in fragments:
        priority, action, minutes_saved, category = _classify_task(fragment)
        preview = _build_automation_preview(fragment, action, priority)
        extracted.append(
            {
                "title": fragment,
                "priority": priority,
                "automation_action": action,
                "automation_preview": preview,
                "minutes_saved": minutes_saved,
                "category": category,
            }
        )
    return extracted


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "priority": row["priority"],
        "automation_action": row["automation_action"],
        "automation_preview": row["automation_preview"],
        "minutes_saved": row["minutes_saved"],
        "category": row["category"],
        "completed": bool(row["completed"]),
        "created_at": row["created_at"],
    }


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iter_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def _normalize_username(raw_username: str) -> str:
    username = raw_username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
        raise HTTPException(
            status_code=400,
            detail="Username must be 3–32 characters using letters, numbers, '.', '-', or '_'.",
        )
    return username


def _create_session(conn: sqlite3.Connection, user_id: int, response: Response) -> None:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=SESSION_TTL_DAYS)
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, user_id, now.isoformat(), expires_at.isoformat()),
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_DAYS * 24 * 60 * 60,
        path="/",
    )


def _resolve_session_user(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None

    now = datetime.now(timezone.utc)
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.username, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if row is None:
            return None
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except ValueError:
            expires_at = now - timedelta(seconds=1)
        if expires_at <= now:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            return None
        return {"id": row["id"], "username": row["username"]}


def get_current_user(request: Request) -> dict[str, Any]:
    user = _resolve_session_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please sign in to access your tasks.")
    return user


def _fetch_tasks_and_stats(conn: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT id, title, priority, automation_action, automation_preview, minutes_saved, category, completed, created_at
        FROM tasks
        WHERE user_id = ?
        ORDER BY completed ASC,
                 CASE priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END,
                 id DESC
        """,
        (user_id,),
    ).fetchall()
    tasks = [_row_to_dict(row) for row in rows]
    total_tasks = len(tasks)
    completed_tasks = sum(1 for t in tasks if t["completed"])
    total_minutes_saved = sum(t["minutes_saved"] for t in tasks)
    return {
        "tasks": tasks,
        "total_tasks": total_tasks,
        "completed_tasks": completed_tasks,
        "total_minutes_saved": total_minutes_saved,
    }


@app.get("/")
def serve_index() -> HTMLResponse:
    for candidate in (INDEX_PATH, Path.cwd() / "index.html"):
        if candidate.exists():
            return HTMLResponse(
                content=candidate.read_text(encoding="utf-8"),
                headers={"Cache-Control": "no-store"},
            )
    raise HTTPException(status_code=404, detail="index.html not found")


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    user = _resolve_session_user(request)
    return {"authenticated": user is not None, "user": user}


@app.post("/api/auth/register")
def register(payload: AuthRequest, response: Response) -> dict[str, Any]:
    username = _normalize_username(payload.username)
    password_hash = _hash_password(payload.password)
    now = datetime.now(timezone.utc).isoformat()

    with get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if existing is not None:
            raise HTTPException(status_code=409, detail="Username is already taken.")

        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, password_hash, now),
        )
        user_id = int(cursor.lastrowid)
        _create_session(conn, user_id, response)
        conn.commit()

    return {"authenticated": True, "user": {"id": user_id, "username": username}}


@app.post("/api/auth/login")
def login(payload: AuthRequest, response: Response) -> dict[str, Any]:
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if row is None or not _verify_password(payload.password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid username or password.")

        user_id = int(row["id"])
        _create_session(conn, user_id, response)
        conn.commit()
        user = {"id": user_id, "username": row["username"]}

    return {"authenticated": True, "user": user}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict[str, Any]:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        with get_connection() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False, "user": None}


@app.post("/api/automate")
def automate_notes(
    payload: AutomateRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    extracted = parse_messy_notes(payload.text)
    if not extracted:
        raise HTTPException(
            status_code=400,
            detail="No actionable tasks could be extracted. Try pasting notes, emails, or action items.",
        )

    user_id = int(current_user["id"])
    now = datetime.now(timezone.utc).isoformat()
    created_tasks: list[dict[str, Any]] = []
    skipped_duplicates = 0

    with get_connection() as conn:
        existing_rows = conn.execute(
            "SELECT title FROM tasks WHERE user_id = ? AND completed = 0",
            (user_id,),
        ).fetchall()
        existing_keys = {row["title"].strip().lower().rstrip(".!") for row in existing_rows}

        for item in extracted:
            key = item["title"].strip().lower().rstrip(".!")
            if key in existing_keys:
                skipped_duplicates += 1
                continue
            existing_keys.add(key)

            cursor = conn.execute(
                """
                INSERT INTO tasks (user_id, title, priority, automation_action, automation_preview, minutes_saved, category, completed, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    user_id,
                    item["title"],
                    item["priority"],
                    item["automation_action"],
                    item["automation_preview"],
                    item["minutes_saved"],
                    item["category"],
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id, title, priority, automation_action, automation_preview, minutes_saved, category, completed, created_at FROM tasks WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            if row is not None:
                created_tasks.append(_row_to_dict(row))
        conn.commit()
        state = _fetch_tasks_and_stats(conn, user_id)

    return {
        "created_count": len(created_tasks),
        "skipped_duplicates": skipped_duplicates,
        "created_tasks": created_tasks,
        **state,
    }


@app.get("/api/tasks")
def list_tasks(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    user_id = int(current_user["id"])
    with get_connection() as conn:
        return _fetch_tasks_and_stats(conn, user_id)


@app.delete("/api/tasks")
def clear_tasks(
    scope: str = "completed",
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    user_id = int(current_user["id"])
    with get_connection() as conn:
        if scope == "all":
            conn.execute("DELETE FROM tasks WHERE user_id = ?", (user_id,))
        else:
            conn.execute("DELETE FROM tasks WHERE user_id = ? AND completed = 1", (user_id,))
        conn.commit()
        state = _fetch_tasks_and_stats(conn, user_id)
    return state


@app.patch("/api/tasks/{task_id}/toggle")
def toggle_task(
    task_id: int,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    user_id = int(current_user["id"])
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, completed FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found")
        new_status = 0 if row["completed"] else 1
        conn.execute(
            "UPDATE tasks SET completed = ? WHERE id = ? AND user_id = ?",
            (new_status, task_id, user_id),
        )
        conn.commit()

        updated_row = conn.execute(
            "SELECT id, title, priority, automation_action, automation_preview, minutes_saved, category, completed, created_at FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        state = _fetch_tasks_and_stats(conn, user_id)

    return {
        "task": _row_to_dict(updated_row) if updated_row is not None else None,
        **state,
    }


@app.delete("/api/tasks/{task_id}")
def delete_task(
    task_id: int,
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    user_id = int(current_user["id"])
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found")
        conn.execute(
            "DELETE FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        )
        conn.commit()
        state = _fetch_tasks_and_stats(conn, user_id)

    return {
        "deleted_id": task_id,
        **state,
    }
