import datetime
import hashlib
import hmac
import os
import secrets
from typing import Optional

import gspread
import pandas as pd
import streamlit as st

ADMIN_PIN = st.secrets.get("ADMIN_PIN", os.environ.get("ADMIN_PIN", "112358"))
SHEET_ID = st.secrets.get("GSHEET_ID", os.environ.get("GSHEET_ID", ""))

PARTICIPANTS_HEADERS = [
    "id",
    "display_name",
    "pin_salt",
    "pin_hash",
    "start_weight",
    "start_locked_at",
    "created_at",
]
WEIGH_INS_HEADERS = ["id", "participant_id", "weight", "recorded_at"]

st.set_page_config(
    page_title="Biggest Loser — % Challenge",
    page_icon="🏆",
    layout="centered",
)


@st.cache_resource
def get_sheets():
    if "gcp_service_account" not in st.secrets or not SHEET_ID:
        st.error("Missing gcp_service_account or GSHEET_ID in Streamlit Secrets.")
        st.stop()
    gc = gspread.service_account_from_dict(dict(st.secrets["gcp_service_account"]))
    sh = gc.open_by_key(SHEET_ID)
    p_ws = sh.worksheet("participants")
    w_ws = sh.worksheet("weigh_ins")
    if p_ws.row_values(1) != PARTICIPANTS_HEADERS:
        p_ws.update("A1:G1", [PARTICIPANTS_HEADERS])
    if w_ws.row_values(1) != WEIGH_INS_HEADERS:
        w_ws.update("A1:D1", [WEIGH_INS_HEADERS])
    return p_ws, w_ws


def load_tables() -> tuple[list[dict], list[dict]]:
    p_ws, w_ws = get_sheets()
    return p_ws.get_all_records(), w_ws.get_all_records()


def next_id(rows: list[dict]) -> int:
    if not rows:
        return 1
    return max(int(r.get("id") or 0) for r in rows) + 1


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

    p_ws, _ = get_sheets()
    rows = p_ws.get_all_records()
    if any(str(r.get("display_name", "")).lower() == clean_name.lower() for r in rows):
        return False, "That display name is already taken."

    salt, pin_hash = hash_pin(pin)
    new_row = [
        next_id(rows),
        clean_name,
        salt,
        pin_hash,
        "",
        "",
        now_iso(),
    ]
    p_ws.append_row(new_row, value_input_option="USER_ENTERED")
    return True, f"Account created for '{clean_name}'. You can now log in."


def authenticate(name: str, pin: str) -> Optional[dict]:
    rows, _ = load_tables()
    for r in rows:
        if str(r.get("display_name", "")).lower() == name.strip().lower():
            if verify_pin(pin, str(r.get("pin_salt", "")), str(r.get("pin_hash", ""))):
                return r
    return None


def set_starting_weight(participant_id: int, weight: float) -> tuple[bool, str]:
    if weight <= 0:
        return False, "Weight must be greater than 0."
    p_ws, w_ws = get_sheets()
    p_rows = p_ws.get_all_records()
    w_rows = w_ws.get_all_records()

    for idx, r in enumerate(p_rows, start=2):
        if int(r["id"]) == participant_id:
            if str(r.get("start_weight", "")).strip() != "":
                return False, "Starting weight is already locked. Ask the admin to reset it if there was a typo."
            ts = now_iso()
            val = round(weight, 2)
            p_ws.update(f"E{idx}:F{idx}", [[val, ts]])
            w_ws.append_row(
                [next_id(w_rows), participant_id, val, ts],
                value_input_option="USER_ENTERED",
            )
            return True, "Starting weight locked in!"
    return False, "Participant not found."


def add_weigh_in(participant_id: int, weight: float) -> tuple[bool, str]:
    if weight <= 0:
        return False, "Weight must be greater than 0."
    p_ws, w_ws = get_sheets()
    p_rows = p_ws.get_all_records()
    w_rows = w_ws.get_all_records()

    participant = next((r for r in p_rows if int(r["id"]) == participant_id), None)
    if not participant or str(participant.get("start_weight", "")).strip() == "":
        return False, "Please set and lock your starting weight first."

    w_ws.append_row(
        [next_id(w_rows), participant_id, round(weight, 2), now_iso()],
        value_input_option="USER_ENTERED",
    )
    return True, "Check-in saved!"


def get_private_history(participant_id: int) -> pd.DataFrame:
    p_rows, w_rows = load_tables()
    p = next((r for r in p_rows if int(r["id"]) == participant_id), None)
    if not p or str(p.get("start_weight", "")).strip() == "":
        return pd.DataFrame()

    start_w = float(p["start_weight"])
    entries = sorted(
        [r for r in w_rows if int(r["participant_id"]) == participant_id],
        key=lambda x: int(x["id"]),
    )
    if not entries:
        return pd.DataFrame()

    data = []
    for idx, r in enumerate(entries):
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
    p_rows, w_rows = load_tables()
    board = []
    for p in p_rows:
        raw_start = str(p.get("start_weight", "")).strip()
        if raw_start == "":
            continue
        start_w = float(raw_start)
        if start_w <= 0:
            continue
        pid = int(p["id"])
        entries = sorted(
            [r for r in w_rows if int(r["participant_id"]) == pid],
            key=lambda x: int(x["id"]),
        )
        if not entries:
            continue
        latest = entries[-1]
        pct_lost = ((start_w - float(latest["weight"])) / start_w) * 100.0
        board.append(
            {
                "Name": p["display_name"],
                "% Lost": round(pct_lost, 2),
                "Check-Ins": max(0, len(entries) - 1),
                "Last Updated": str(latest.get("recorded_at", ""))[:10] or "-",
            }
        )

    if not board:
        return pd.DataFrame()

    df = pd.DataFrame(board).sort_values(by="% Lost", ascending=False).reset_index(drop=True)
    df.insert(0, "Rank", df["% Lost"].rank(method="min", ascending=False).astype(int))
    return df


def _delete_weigh_ins_for_participant(w_ws, participant_id: int) -> None:
    vals = w_ws.get_all_values()
    rows_to_delete = [
        idx
        for idx, row in enumerate(vals[1:], start=2)
        if row and str(row[1]).strip() == str(participant_id)
    ]
    for idx in reversed(rows_to_delete):
        w_ws.delete_rows(idx)


def admin_unlock_start_weight(display_name: str, new_start_weight: Optional[float]) -> tuple[bool, str]:
    p_ws, w_ws = get_sheets()
    p_rows = p_ws.get_all_records()
    target_idx = next(
        (idx for idx, r in enumerate(p_rows, start=2) if str(r["display_name"]).lower() == display_name.strip().lower()),
        None,
    )
    if target_idx is None:
        return False, "Participant not found."
    pid = int(p_rows[target_idx - 2]["id"])

    if new_start_weight is None:
        p_ws.update(f"E{target_idx}:F{target_idx}", [["", ""]])
        _delete_weigh_ins_for_participant(w_ws, pid)
        return True, f"Reset starting weight & history for '{display_name}'."

    if new_start_weight <= 0:
        return False, "Weight must be greater than 0."
    ts = now_iso()
    val = round(new_start_weight, 2)
    p_ws.update(f"E{target_idx}:F{target_idx}", [[val, ts]])
    _delete_weigh_ins_for_participant(w_ws, pid)
    w_rows = w_ws.get_all_records()
    w_ws.append_row([next_id(w_rows), pid, val, ts], value_input_option="USER_ENTERED")
    return True, f"Updated locked starting weight for '{display_name}'."


def admin_delete_participant(display_name: str) -> tuple[bool, str]:
    p_ws, w_ws = get_sheets()
    p_rows = p_ws.get_all_records()
    target_idx = next(
        (idx for idx, r in enumerate(p_rows, start=2) if str(r["display_name"]).lower() == display_name.strip().lower()),
        None,
    )
    if target_idx is None:
        return False, "Participant not found."
    pid = int(p_rows[target_idx - 2]["id"])
    _delete_weigh_ins_for_participant(w_ws, pid)
    p_ws.delete_rows(target_idx)
    return True, f"Deleted account '{display_name}'."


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
            width="stretch",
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
                        st.session_state.user_id = int(user["id"])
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

        p_rows, _ = load_tables()
        p_row = next((r for r in p_rows if int(r["id"]) == pid), None)
        if not p_row:
            st.warning("Account not found. Please log out.")
        elif str(p_row.get("start_weight", "")).strip() == "":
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
            start_w = float(p_row["start_weight"])
            st.success(
                f"Starting weight locked at **{start_w:.1f} lbs** "
                f"(on {p_row.get('start_locked_at', '')}). Only you can see this number."
            )
            with st.form("checkin_form"):
                cw = st.number_input(
                    "New Check-In Weight (lbs)",
                    min_value=50.0,
                    max_value=800.0,
                    step=0.1,
                    value=start_w,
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
                    width="stretch",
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
        p_rows, _ = load_tables()
        names = sorted(str(r["display_name"]) for r in p_rows)
        if not names:
            st.info("No participants registered yet.")
        else:
            target = st.selectbox("Select Participant", names)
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
    elif entered_admin_pin:
        st.error("Incorrect Admin PIN.")
