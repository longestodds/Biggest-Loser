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

    df = pd.DataFrame(board).sort_values(by="% Lost", ascending=False).reset_index(drop=True)
    df.insert(0, "Rank", df["% Lost"].rank(method="min", ascending=False).astype(int))
    return df


def admin_unlock_start_weight(display_name: str, new_start_weight: Optional[float]) -> tuple[bool, str]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM participants WHERE LOWER(display_name) = LOWER(?)",
            (display_name.strip(),),
        ).fetchone()
        if not row:
            return False, "Participant not found."
        pid = row["id"]
        if new_start_weight is None:
            conn.execute(
                "UPDATE participants SET start_weight = NULL, start_locked_at = NULL WHERE id = ?",
                (pid,),
            )
            conn.execute("DELETE FROM weigh_ins WHERE participant_id = ?", (pid,))
            return True, f"Reset starting weight & history for '{display_name}'."
        if new_start_weight <= 0:
            return False, "Weight must be greater than 0."
        ts = now_iso()
        conn.execute(
            "UPDATE participants SET start_weight = ?, start_locked_at = ? WHERE id = ?",
            (round(new_start_weight, 2), ts, pid),
        )
        first = conn.execute(
            "SELECT id FROM weigh_ins WHERE participant_id = ? ORDER BY id ASC LIMIT 1",
            (pid,),
        ).fetchone()
        if first:
            conn.execute(
                "UPDATE weigh_ins SET weight = ? WHERE id = ?",
                (round(new_start_weight, 2), first["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO weigh_ins (participant_id, weight, recorded_at) VALUES (?, ?, ?)",
                (pid, round(new_start_weight, 2), ts),
            )
        return True, f"Updated locked starting weight for '{display_name}'."


init_db()

if "user_id" not in st.session_state:
    st.session_state.user_id = None
if "user_name" not in st.session_state:
    st.session_state.user_name = None

st.title("🏆 Weight-Loss % Challenge")
st.caption(
    "Raw weights are stored privately behind your PIN. "
    "The scoreboard **only** displays percentage of body weight lost."
)

tab_board, tab_checkin, tab_admin = st.tabs(["📊 Scoreboard", "🔒 Private Check-In", "🛠️ Admin"])

with tab_board:
    st.subheader("Leaderboard (% Body Weight Lost)")
    board_df = get_public_scoreboard()
    if board_df.empty:
        st.info("No participants have locked in a starting weight yet. Head to **Private Check-In** to join!")
    else:
        top = board_df.iloc[0]
        c1, c2 = st.columns(2)
        c1.metric("Current Leader", top["Name"], f"{top['% Lost']:+.2f}%")
        c2.metric("Active Participants", len(board_df))

        st.dataframe(
            board_df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Rank": st.column_config.NumberColumn("Rank", format="#%d"),
                "% Lost": st.column_config.NumberColumn("% Lost", format="%.2f%%"),
            },
        )

with tab_checkin:
    if st.session_state.user_id is None:
        auth_mode = st.radio("Account", ["Log In", "Create New Account"], horizontal=True)

        if auth_mode == "Log In":
            with st.form("login_form"):
                name = st.text_input("Display Name (as shown on scoreboard)")
                pin = st.text_input("PIN", type="password")
                submitted = st.form_submit_button("Log In")
                if submitted:
                    user = authenticate(name, pin)
                    if user:
                        st.session_state.user_id = user["id"]
                        st.session_state.user_name = user["display_name"]
                        st.rerun()
                    else:
                        st.error("Invalid display name or PIN.")
        else:
            with st.form("register_form"):
                new_name = st.text_input("Choose a Display Name")
                new_pin = st.text_input("Choose a Numeric PIN (4+ digits)", type="password")
                confirm_pin = st.text_input("Confirm PIN", type="password")
                submitted = st.form_submit_button("Create Account")
                if submitted:
                    if new_pin != confirm_pin:
                        st.error("PINs do not match.")
                    else:
                        ok, msg = register_participant(new_name, new_pin)
                        st.success(msg) if ok else st.error(msg)
    else:
        pid = st.session_state.user_id
        pname = st.session_state.user_name

        col_head, col_out = st.columns([4, 1])
        col_head.subheader(f"Welcome, {pname}")
        if col_out.button("Log Out"):
            st.session_state.user_id = None
            st.session_state.user_name = None
            st.rerun()

        with get_conn() as conn:
            p_row = conn.execute(
                "SELECT start_weight, start_locked_at FROM participants WHERE id = ?",
                (pid,),
            ).fetchone()

        if p_row["start_weight"] is None:
            st.warning(
                "Set your **starting weight**. Once saved, it will be **locked** "
                "so the baseline stays fair for everyone."
            )
            with st.form("start_weight_form"):
                sw = st.number_input("Starting Weight (lbs)", min_value=50.0, max_value=800.0, step=0.1, value=200.0)
                confirm = st.checkbox("I confirm this is my accurate starting weight.")
                submitted = st.form_submit_button("Lock Starting Weight")
                if submitted:
                    if not confirm:
                        st.error("Please check the confirmation box first.")
                    else:
                        ok, msg = set_starting_weight(pid, sw)
                        if ok:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)
        else:
            st.success(
                f"Starting weight locked at **{p_row['start_weight']:.1f} lbs** "
                f"(on {p_row['start_locked_at']}). Only you can see this number."
            )
            with st.form("checkin_form"):
                cw = st.number_input(
                    "New Check-In Weight (lbs)",
                    min_value=50.0,
                    max_value=800.0,
                    step=0.1,
                    value=float(p_row["start_weight"]),
                )
                submitted = st.form_submit_button("Save Weekly Check-In")
                if submitted:
                    ok, msg = add_weigh_in(pid, cw)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

            st.markdown("#### Your Private History")
            hist = get_private_history(pid)
            if not hist.empty:
                st.dataframe(
                    hist,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Weight (lbs)": st.column_config.NumberColumn(format="%.1f"),
                        "% Lost": st.column_config.NumberColumn(format="%.2f%%"),
                    },
                )

with tab_admin:
    st.subheader("Admin Override (Fix Starting Weight Typos)")
    entered_admin_pin = st.text_input("Admin PIN", type="password")
    if entered_admin_pin and hmac.compare_digest(entered_admin_pin, ADMIN_PIN):
        st.success("Admin mode unlocked.")
        with get_conn() as conn:
            names = [r["display_name"] for r in conn.execute("SELECT display_name FROM participants ORDER BY display_name")]
        if not names:
            st.info("No participants registered yet.")
        else:
            target = st.selectbox("Select Participant", names)
            action = st.radio(
                "Action",
                ["Update locked starting weight", "Reset participant completely"],
                horizontal=True,
            )
            if action == "Update locked starting weight":
                new_sw = st.number_input("Corrected Starting Weight (lbs)", min_value=50.0, max_value=800.0, step=0.1, value=200.0)
                if st.button("Apply Correction"):
                    ok, msg = admin_unlock_start_weight(target, new_sw)
                    st.success(msg) if ok else st.error(msg)
            else:
                if st.button("Reset Starting Weight & Check-Ins"):
                    ok, msg = admin_unlock_start_weight(target, None)
                    st.success(msg) if ok else st.error(msg)
    elif entered_admin_pin:
        st.error("Incorrect Admin PIN.")

def admin_delete_participant(display_name: str) -> tuple[bool, str]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM participants WHERE LOWER(display_name) = LOWER(?)",
            (display_name.strip(),),
        ).fetchone()
        if not row:
            return False, "Participant not found."
        conn.execute("DELETE FROM participants WHERE id = ?", (row["id"],))
        return True, f"Deleted account '{display_name}'."
            action = st.radio(
                "Action",
                [
                    "Update locked starting weight",
                    "Reset participant completely",
                    "Delete account permanently",
                ],
                horizontal=True,
            )
            if action == "Update locked starting weight":
                new_sw = st.number_input("Corrected Starting Weight (lbs)", min_value=50.0, max_value=800.0, step=0.1, value=200.0)
                if st.button("Apply Correction"):
                    ok, msg = admin_unlock_start_weight(target, new_sw)
                    st.success(msg) if ok else st.error(msg)
            elif action == "Reset participant completely":
                if st.button("Reset Starting Weight & Check-Ins"):
                    ok, msg = admin_unlock_start_weight(target, None)
                    st.success(msg) if ok else st.error(msg)
            else:
                if st.button("Permanently Delete Account"):
                    ok, msg = admin_delete_participant(target)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
