import datetime
import hashlib
import hmac
import os
import secrets
import sqlite3
from typing import Optional

import pandas as pd
import streamlit as st

DB_PATH = os.environ.get("CHALLENGE_DB_PATH", "challenge.db")
ADMIN_PIN = os.environ.get("ADMIN_PIN", "admin1234")

st.set_page_config(
    page_title="Biggest Loser — % Challenge",
    page_icon="🏆",
    layout="centered",
)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name TEXT UNIQUE NOT NULL,
                pin_salt TEXT NOT NULL,
                pin_hash TEXT NOT NULL,
                start_weight REAL,
                start_locked_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weigh_ins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                participant_id INTEGER NOT NULL,
                weight REAL NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (participant_id) REFERENCES participants(id) ON DELETE CASCADE
            )
            """
        )


def hash_pin(pin: str, salt: Optional[str] = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{pin}".encode("utf-8")).hexdigest()
    return salt, digest


def verify_pin(pin: str, salt: str, expected_hash: str) -> bool:
    _, candidate = hash_pin(pin, salt)
    return hmac.compare_digest(candidate, expected_hash)


def now_iso() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def register_participant(name: str, pin: str) -> tuple[bool, str]:
    clean_name = name.strip()
    if len(clean_name) < 2:
        return False, "Display name must be at least 2 characters."
    if not pin.isdigit() or len(pin) < 4:
        return False, "PIN must be at least 4 digits."

    salt, pin_hash = hash_pin(pin)
    try:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO participants (display_name, pin_salt, pin_hash, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (clean_name, salt, pin_hash, now_iso()),
            )
        return True, f"Account created for '{clean_name}'. You can now log in."
    except sqlite3.IntegrityError:
        return False, "That display name is already taken."


def authenticate(name: str, pin: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM participants WHERE LOWER(display_name) = LOWER(?)",
            (name.strip(),),
        ).fetchone()
    if row and verify_pin(pin, row["pin_salt"], row["pin_hash"]):
        return dict(row)
    return None


def set_starting_weight(participant_id: int, weight: float) -> tuple[bool, str]:
    if weight <= 0:
        return False, "Weight must be greater than 0."
    with get_conn() as conn:
        row = conn.execute(
            "SELECT start_weight FROM participants WHERE id = ?",
            (participant_id,),
        ).fetchone()
        if row is None:
            return False, "Participant not found."
        if row["start_weight"] is not None:
            return False, "Starting weight is already locked. Ask the admin to reset it if there was a typo."
        ts = now_iso()
        conn.execute(
            "UPDATE participants SET start_weight = ?, start_locked_at = ? WHERE id = ?",
            (round(weight, 2), ts, participant_id),
        )
        conn.execute(
            "INSERT INTO weigh_ins (participant_id, weight, recorded_at) VALUES (?, ?, ?)",
            (participant_id, round(weight, 2), ts),
        )
    return True, "Starting weight locked in!"


def add_weigh_in(participant_id: int, weight: float) -> tuple[bool, str]:
    if weight <= 0:
        return False, "Weight must be greater than 0."
    with get_conn() as conn:
        row = conn.execute(
            "SELECT start_weight FROM participants WHERE id = ?",
            (participant_id,),
        ).fetchone()
        if row is None or row["start_weight"] is None:
            return False, "Please set and lock your starting weight first."
        conn.execute(
            "INSERT INTO weigh_ins (participant_id, weight, recorded_at) VALUES (?, ?, ?)",
            (participant_id, round(weight, 2), now_iso()),
        )
    return True, "Check-in saved!"


def get_private_history(participant_id: int) -> pd.DataFrame:
    with get_conn() as conn:
        p = conn.execute(
            "SELECT start_weight FROM participants WHERE id = ?",
            (participant_id,),
        ).fetchone()
        rows = conn.execute(
            """
            SELECT weight, recorded_at
            FROM weigh_ins
            WHERE participant_id = ?
            ORDER BY id ASC
            """,
            (participant_id,),
        ).fetchall()

    if not rows or not p or p["start_weight"] is None:
        return pd.DataFrame()

    start_w = float(p["start_weight"])
    data = []
    for idx, r in enumerate(rows):
        w = float(r["weight"])
        pct_lost = ((start_w - w) / start_w) * 100.0
        data.append(
            {
                "Check-In": "Start" if idx == 0 else f"#{idx}",
                "Date": r["recorded_at"],
                "Weight (lbs)": round(w, 1),
                "% Lost": round(pct_lost, 2),
            }
        )
    return pd.DataFrame(data)


def get_public_scoreboard() -> pd.DataFrame:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                p.id,
                p.display_name,
                p.start_weight,
                (SELECT w.weight FROM weigh_ins w
                 WHERE w.participant_id = p.id
                 ORDER BY w.id DESC LIMIT 1) AS latest_weight,
                (SELECT w.recorded_at FROM weigh_ins w
                 WHERE w.participant_id = p.id
                 ORDER BY w.id DESC LIMIT 1) AS last_updated,
                (SELECT COUNT(*) FROM weigh_ins w
                 WHERE w.participant_id = p.id) AS total_entries
            FROM participants p
            WHERE p.start_weight IS NOT NULL
            """
        ).fetchall()

    board = []
    for r in rows:
        start_w = float(r["start_weight"])
        latest_w = r["latest_weight"]
        if latest_w is None or start_w <= 0:
            continue
        pct_lost = ((start_w - float(latest_w)) / start_w) * 100.0
        board.append(
            {
                "Name": r["display_name"],
                "% Lost": round(pct_lost, 2),
                "Check-Ins": max(0, int(r["total_entries"]) - 1),
                "Last Updated": r["last_updated"][:10] if r["last_updated"] else "-",
            }
        )

    if not board:
        return pd.DataFrame()

    df = pd.DataFrame(board).sort_values(by="% Lost", ascending=False).reset_index
