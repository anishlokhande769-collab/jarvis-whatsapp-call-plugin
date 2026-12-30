"""
Skill — Smart Call Memory & Caller Briefing (Local SQLite)

Stores caller notes and call summaries in `memory/call_memory.db` and recalls
past context by caller name or phone number.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path


def _db_path() -> Path:
    p = Path(__file__).resolve().parent.parent / "memory" / "call_memory.db"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(str(_db_path()), timeout=5.0)
    con.execute(
        "CREATE TABLE IF NOT EXISTS call_history ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "caller TEXT NOT NULL, "
        "phone TEXT DEFAULT '', "
        "summary TEXT NOT NULL, "
        "ts TEXT NOT NULL)"
    )
    con.commit()
    return con


def log_call_note(caller: str, summary: str, phone: str = "") -> str:
    """Logs a note or call summary for a caller in local SQLite call_memory.db."""
    c = (caller or "Unknown").strip()
    s = (summary or "").strip()
    if not s:
        return "Please provide a summary or note to log."
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as con:
        con.execute(
            "INSERT INTO call_history (caller, phone, summary, ts) VALUES (?, ?, ?, ?)",
            (c, (phone or "").strip(), s, ts),
        )
        con.commit()
    return f"Saved call note for {c} at {ts}."


def recall_caller_history(caller: str, limit: int = 5) -> str:
    """Recalls past call notes and summaries matching a caller name or phone number."""
    q = f"%{(caller or '').strip()}%"
    lim = max(1, min(20, int(limit or 5)))
    with _conn() as con:
        rows = con.execute(
            "SELECT caller, phone, summary, ts FROM call_history "
            "WHERE caller LIKE ? OR phone LIKE ? ORDER BY id DESC LIMIT ?",
            (q, q, lim),
        ).fetchall()
    if not rows:
        return f"No prior call history found for '{caller}'."
    return "Call history:\n" + "\n".join(
        f"- [{ts}] {c}{f' ({ph})' if ph else ''}: {sm}" for c, ph, sm, ts in rows
    )


TOOLS = [
    {
        "name": "log_call_note",
        "description": "Save a WhatsApp call note or summary for a caller in local call memory.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "caller": {"type": "STRING", "description": "Caller name."},
                "summary": {"type": "STRING", "description": "Call summary or note."},
                "phone": {"type": "STRING", "description": "Optional phone number."},
            },
            "required": ["caller", "summary"],
        },
        "handler": log_call_note,
    },
    {
        "name": "recall_caller_history",
        "description": "Recall past WhatsApp call notes and context for a caller by name or number.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "caller": {"type": "STRING", "description": "Caller name or phone number."},
                "limit": {"type": "INTEGER", "description": "Max entries to return (default 5)."},
            },
            "required": ["caller"],
        },
        "handler": recall_caller_history,
    },
]
