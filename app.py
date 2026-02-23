import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
import smtplib
from zoneinfo import ZoneInfo

from flask import Flask, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from matching import (
    CLIENT_QUESTIONS,
    CLINICIAN_QUESTIONS,
    CONCERN_TAXONOMY,
    EXPERIENCE_TAGS,
    match_client_to_clinicians,
    minimal_client_metadata,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
IS_POSTGRES = bool(DATABASE_URL)
DB_PATH = "/tmp/alliance_matching.db" if os.getenv("VERCEL") and not IS_POSTGRES else os.path.join(BASE_DIR, "alliance_matching.db")
TOP_N = int(os.getenv("TOP_N_MATCHES", "3"))
TRANSIENT_TTL_HOURS = int(os.getenv("TRANSIENT_TTL_HOURS", "2"))

AVAILABILITY_BLOCKS = [
    "weekday_morning",
    "weekday_afternoon",
    "weekday_evening",
    "saturday_morning",
    "saturday_afternoon",
    "saturday_evening",
]

QUESTION_TYPES = ["text", "multiple choice", "checkbox", "number scale", "boolean"]
EMAIL_STATUSES = ["draft", "opened", "marked_sent", "cancelled", "failed"]
EMAIL_TYPES = [
    "screener_invite",
    "assignment_next_steps",
    "triage_internal",
    "reminder",
    "schedule_published",
    "pto_decision",
    "other",
    "board_update",
    "board_meeting",
    "board_vote",
]
BOARD_EMAIL_GRID_TYPES = [("board_update", "Update"), ("board_meeting", "Board Meeting"), ("board_vote", "Vote")]
SESSION_FORMATS = ["in_person", "telehealth"]
EVENT_TYPES = ["in_office_block", "session", "supervision", "group", "hold", "meeting", "PTO"]
OFFICE_ROOM_TYPES = ["standard", "large", "group", "play"]
LICENSE_TYPES = ["LCPC", "LCSW", "LMFT", "MFT", "LPC", "Psychologist", "master's level intern"]
LANGUAGE_OPTIONS = [
    "English",
    "Spanish",
    "Arabic",
    "Armenian",
    "Chinese",
    "Farsi",
    "French",
    "Hindi",
    "Korean",
    "Polish",
    "Portuguese",
    "Russian",
    "Tagalog",
    "Urdu",
    "Vietnamese",
]
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
LOCAL_TZ = ZoneInfo("America/Chicago")
DEFAULT_CRON_SCHEDULE_MONTHLY = "0 14 20 * *"
DEFAULT_CRON_SCHEDULE_PTO = "5 14 1 * *"
QUESTION_SECTIONS = {
    "client": [
        "Schedule matching",
        "Your Concerns",
        "Safety",
        "Your Preferences",
        "Identity",
        "Goals",
    ],
    "clinician": [
        "Identity & Role",
        "Hard Filters",
        "Clinical Fit",
        "Alliance Style",
        "Operations",
    ],
}

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
DEFAULT_STAFF_PASSWORD = "Gardening"
DEFAULT_ADMIN_PASSWORD = "Garden850Refuge"
DEFAULT_BOARD_PASSWORD = "GrowingThings"


@app.template_filter("labelize")
def labelize(value):
    return str(value).replace("_", " ").strip()


def _default_location_hours():
    # Mon-Sat open 09:00-17:00, Sun closed.
    default_hours = list(range(9, 17))
    return {
        "0": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "1": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "2": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "3": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "4": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "5": {"closed": False, "open": "09:00", "close": "17:00", "open_hours": default_hours},
        "6": {"closed": True, "open": "09:00", "close": "17:00", "open_hours": []},
    }


def _default_operating_hours():
    # Mon-Sat open 08:00-20:00, Sun closed.
    return {
        "0": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "1": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "2": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "3": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "4": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "5": {"closed": False, "open": "08:00", "close": "20:00", "open_hours": list(range(8, 20))},
        "6": {"closed": True, "open": "08:00", "close": "20:00", "open_hours": []},
    }


def _parse_deadline_time(value, default_hour=17, default_minute=0):
    try:
        hour_str, minute_str = str(value or "").strip().split(":")
        hour = max(0, min(23, int(hour_str)))
        minute = max(0, min(59, int(minute_str)))
        return hour, minute
    except Exception:
        return default_hour, default_minute


def _hour_minute_to_hhmm(hour, minute=0):
    return f"{max(0, min(23, int(hour or 0))):02d}:{max(0, min(59, int(minute or 0))):02d}"


def _format_local_display(dt_local):
    if not dt_local:
        return ""
    return dt_local.strftime("%m/%d/%y %I:%M %p").replace(" 0", " ")


def db_conn():
    if IS_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(DATABASE_URL, row_factory=dict_row)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _adapt_query(query, params):
    if not IS_POSTGRES:
        return query
    if isinstance(params, dict):
        return re.sub(r":([a-zA-Z_][a-zA-Z0-9_]*)", r"%(\1)s", query)
    return query.replace("?", "%s")


def db_execute(conn, query, params=None):
    if params is None:
        params = ()
    return conn.execute(_adapt_query(query, params), params)


def _is_staff_authenticated():
    return bool(session.get("is_staff"))


def _is_admin_authenticated():
    return bool(session.get("is_admin"))


def _is_board_authenticated():
    return bool(session.get("is_board"))


def _is_clinician_authenticated():
    return bool(session.get("clinician_id"))


def _require_staff_auth(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not _is_staff_authenticated():
            flash("Staff login required.", "error")
            return redirect(url_for("staff_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_admin_access(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not _is_admin_authenticated():
            flash("Administration login required.", "error")
            return redirect(url_for("admin_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_admin_or_board_access(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not (_is_admin_authenticated() or _is_board_authenticated()):
            flash("Administration or Board login required.", "error")
            return redirect(url_for("board_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_admin_or_board_or_clinician(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not (_is_admin_authenticated() or _is_board_authenticated() or _is_clinician_authenticated()):
            flash("Login required.", "error")
            return redirect(url_for("board_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_staff_or_board_auth(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not (_is_staff_authenticated() or _is_board_authenticated()):
            flash("Staff or Board login required.", "error")
            return redirect(url_for("board_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_staff_or_admin(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not (_is_staff_authenticated() or _is_admin_authenticated()):
            flash("Staff or Administration login required.", "error")
            return redirect(url_for("staff_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def _require_clinician_auth(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not _is_clinician_authenticated():
            flash("Clinician login required.", "error")
            return redirect(url_for("clinician_login", next=request.path))
        return view_func(*args, **kwargs)

    return wrapper


def init_db():
    conn = db_conn()
    cur = conn.cursor()
    def safe_add_column(table_name, column_sql):
        try:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_sql}")
        except Exception:
            pass
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ClinicianProfiles (
            clinician_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL,
            license_type TEXT,
            start_date TEXT,
            required_hours_per_week REAL DEFAULT 12,
            clinician_email TEXT,
            clinician_phone TEXT,
            is_active INTEGER DEFAULT 1,
            gender_identity TEXT,
            sexual_identity TEXT,
            legal_states TEXT,
            formats TEXT,
            modalities_offered TEXT,
            languages TEXT,
            availability_blocks TEXT,
            payment_options TEXT,
            age_range_min INTEGER,
            age_range_max INTEGER,
            exclusions_not_appropriate TEXT,
            exclusions_notes TEXT,
            focus_areas_top TEXT,
            acuity_comfort TEXT,
            risk_suicide INTEGER DEFAULT 0,
            risk_ipv INTEGER DEFAULT 0,
            risk_sud INTEGER DEFAULT 0,
            risk_psychosis INTEGER DEFAULT 0,
            trauma_capability TEXT,
            trauma_methods TEXT,
            structure INTEGER,
            directness INTEGER,
            pace INTEGER,
            emotion_somatic_emphasis INTEGER,
            homework_frequency INTEGER,
            guidance_ratio INTEGER,
            orientation_feel TEXT,
            spirituality_integration_stance TEXT,
            experience_tags TEXT,
            preferred_total_hours INTEGER,
            preferred_in_office_hours_json TEXT,
            preferred_telehealth_hours_json TEXT,
            site_supervisor_required INTEGER DEFAULT 0,
            caseload_current INTEGER,
            is_accepting_new_clients INTEGER DEFAULT 1,
            last_updated TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS MatchRecords (
            intake_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            minimal_client_metadata TEXT NOT NULL,
            ranked_matches TEXT,
            final_assignment_clinician_id TEXT,
            assignment_status TEXT NOT NULL,
            notification_status TEXT NOT NULL,
            notes_internal TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS AppConfig (
            config_key TEXT PRIMARY KEY,
            config_value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS TransientScreeners (
            intake_id TEXT PRIMARY KEY,
            answers_json TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS Locations (
            id TEXT PRIMARY KEY,
            nickname TEXT,
            name TEXT NOT NULL,
            address1 TEXT,
            address2 TEXT,
            city TEXT,
            state TEXT,
            zip TEXT,
            hours_json TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS Offices (
            id TEXT PRIMARY KEY,
            location_id TEXT NOT NULL,
            name TEXT NOT NULL,
            nickname TEXT,
            room_type TEXT DEFAULT 'standard',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ClinicianInOfficeHours (
            id TEXT PRIMARY KEY,
            clinician_id TEXT NOT NULL,
            location_id TEXT NOT NULL,
            day_of_week INTEGER NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            effective_from TEXT,
            effective_to TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ScheduleEvents (
            id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            clinician_id TEXT,
            session_format TEXT,
            client_ref TEXT,
            location_id TEXT NOT NULL,
            office_id TEXT,
            start_at_utc TEXT NOT NULL,
            end_at_utc TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'scheduled',
            title TEXT,
            notes TEXT,
            out_of_office_flag INTEGER DEFAULT 0,
            out_of_office_override INTEGER DEFAULT 0,
            out_of_office_override_by_user_id TEXT,
            out_of_office_override_at TEXT,
            out_of_office_reason TEXT,
            source TEXT DEFAULT 'manual_staff',
            locked INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS EmailOutbox (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            created_by TEXT,
            related_intake_id TEXT,
            related_match_record_id TEXT,
            email_type TEXT NOT NULL DEFAULT 'other',
            to_email TEXT NOT NULL,
            cc_email TEXT,
            bcc_email TEXT,
            subject TEXT NOT NULL,
            body_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            opened_at TEXT,
            marked_sent_at TEXT,
            error_message TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS StaffSettings (
            id TEXT PRIMARY KEY,
            room_buffer_minutes INTEGER DEFAULT 10,
            clinician_buffer_minutes INTEGER DEFAULT 0,
            default_location_id TEXT,
            operating_hours_json TEXT,
            swap_deadline_day INTEGER DEFAULT 25,
            swap_deadline_hour INTEGER DEFAULT 17,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ClientDirectory (
            id TEXT PRIMARY KEY,
            intake_id TEXT UNIQUE,
            client_name TEXT,
            client_email TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS OfficeOverrideAudit (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            override_type TEXT NOT NULL,
            staff_user_id TEXT,
            created_at TEXT NOT NULL,
            note TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ClinicianMonthlyPreferences (
            pref_id TEXT PRIMARY KEY,
            clinician_id TEXT NOT NULL,
            month TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            is_late INTEGER DEFAULT 0,
            unavailable_days TEXT,
            cannot_work_evenings INTEGER DEFAULT 0,
            max_days_per_week INTEGER,
            max_consecutive_hours INTEGER,
            preferred_days TEXT,
            preferred_time_blocks TEXT,
            preferred_location_id TEXT,
            preferred_room_type TEXT,
            cluster_days INTEGER DEFAULT 0,
            target_hours_per_week REAL,
            notes TEXT,
            UNIQUE (clinician_id, month)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS FairnessLedger (
            fairness_id TEXT PRIMARY KEY,
            clinician_id TEXT NOT NULL,
            month TEXT NOT NULL,
            prime_hours_assigned REAL DEFAULT 0,
            prime_points_assigned REAL DEFAULT 0,
            notes TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (clinician_id, month)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS PTOLedger (
            pto_ledger_id TEXT PRIMARY KEY,
            clinician_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            minutes INTEGER NOT NULL,
            effective_at TEXT NOT NULL,
            month_ref TEXT,
            memo TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS PTORequests (
            request_id TEXT PRIMARY KEY,
            clinician_id TEXT NOT NULL,
            start_at_utc TEXT NOT NULL,
            end_at_utc TEXT NOT NULL,
            reason TEXT,
            status TEXT NOT NULL DEFAULT 'requested',
            created_at TEXT NOT NULL,
            reviewed_by TEXT,
            reviewed_at TEXT,
            review_note TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS SchedulerRuns (
            run_id TEXT PRIMARY KEY,
            month TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            status TEXT NOT NULL,
            triggered_by TEXT NOT NULL,
            mode TEXT NOT NULL,
            summary_json TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS JobLocks (
            job_key TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            lock_until TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ScheduleMonths (
            month TEXT PRIMARY KEY,
            preferences_locked_at TEXT,
            published_at TEXT,
            published_run_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ScheduleSwapRequests (
            request_id TEXT PRIMARY KEY,
            month TEXT NOT NULL,
            requester_clinician_id TEXT NOT NULL,
            own_event_id TEXT NOT NULL,
            target_event_id TEXT NOT NULL,
            target_clinician_id TEXT NOT NULL,
            note TEXT,
            status TEXT NOT NULL DEFAULT 'requested',
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            accepted_by_clinician_id TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS RoomSchedulers (
            scheduler_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    safe_add_column("ClinicianProfiles", "license_type TEXT")
    safe_add_column("ClinicianProfiles", "start_date TEXT")
    safe_add_column("ClinicianProfiles", "required_hours_per_week REAL DEFAULT 12")
    safe_add_column("ClinicianProfiles", "clinician_email TEXT")
    safe_add_column("ClinicianProfiles", "clinician_phone TEXT")
    safe_add_column("ClinicianProfiles", "is_active INTEGER DEFAULT 1")
    safe_add_column("ClinicianProfiles", "preferred_total_hours INTEGER")
    safe_add_column("ClinicianProfiles", "sexual_identity TEXT")
    safe_add_column("ClinicianProfiles", "preferred_in_office_hours_json TEXT")
    safe_add_column("ClinicianProfiles", "preferred_telehealth_hours_json TEXT")
    safe_add_column("ClinicianProfiles", "site_supervisor_required INTEGER DEFAULT 0")
    safe_add_column("Locations", "nickname TEXT")
    safe_add_column("Locations", "hours_json TEXT")
    safe_add_column("ScheduleEvents", "out_of_office_flag INTEGER DEFAULT 0")
    safe_add_column("ScheduleEvents", "out_of_office_override INTEGER DEFAULT 0")
    safe_add_column("ScheduleEvents", "out_of_office_override_by_user_id TEXT")
    safe_add_column("ScheduleEvents", "out_of_office_override_at TEXT")
    safe_add_column("ScheduleEvents", "out_of_office_reason TEXT")
    safe_add_column("ScheduleEvents", "source TEXT DEFAULT 'manual_staff'")
    safe_add_column("ScheduleEvents", "locked INTEGER DEFAULT 0")
    safe_add_column("Offices", "nickname TEXT")
    cur.execute("UPDATE Offices SET nickname = name WHERE nickname IS NULL OR nickname = ''")
    safe_add_column("ClientDirectory", "is_active INTEGER DEFAULT 1")
    safe_add_column("StaffSettings", "prime_start_hour INTEGER DEFAULT 16")
    safe_add_column("StaffSettings", "prime_end_hour INTEGER DEFAULT 19")
    safe_add_column("StaffSettings", "operating_start_hour INTEGER DEFAULT 8")
    safe_add_column("StaffSettings", "operating_end_hour INTEGER DEFAULT 20")
    safe_add_column("StaffSettings", "monthly_preference_deadline_day INTEGER DEFAULT 20")
    safe_add_column("StaffSettings", "monthly_preference_deadline_hour INTEGER DEFAULT 17")
    safe_add_column("StaffSettings", "monthly_preference_deadline_minute INTEGER DEFAULT 0")
    safe_add_column("StaffSettings", "swap_deadline_day INTEGER DEFAULT 25")
    safe_add_column("StaffSettings", "swap_deadline_hour INTEGER DEFAULT 17")
    safe_add_column("StaffSettings", "swap_deadline_minute INTEGER DEFAULT 0")
    safe_add_column("StaffSettings", "operating_hours_json TEXT")
    safe_add_column("StaffSettings", "fairness_lookback_months INTEGER DEFAULT 3")
    safe_add_column("StaffSettings", "pto_day_minutes INTEGER DEFAULT 480")
    safe_add_column("StaffSettings", "pto_days_per_year REAL DEFAULT 10")
    safe_add_column("StaffSettings", "pto_waiting_period_days INTEGER DEFAULT 90")
    safe_add_column("StaffSettings", "prime_hours_last_calculated_at TEXT")
    safe_add_column("StaffSettings", "prime_hours_last_calculated_month TEXT")
    safe_add_column("StaffSettings", "prime_hours_last_calculated_by TEXT")
    safe_add_column("StaffSettings", "prime_hours_calc_summary_json TEXT")
    safe_add_column("ClinicianMonthlyPreferences", "in_office_location_id TEXT")
    safe_add_column("ClinicianMonthlyPreferences", "in_office_availability_json TEXT")
    conn.commit()
    conn.close()
    _load_staff_auth()
    _load_auth_passwords()
    _ensure_staff_settings()
    _ensure_default_location_seed()


def _default_question_list(raw_questions, target, default_section):
    result = []
    for idx, text in enumerate(raw_questions, start=1):
        result.append(
            {
                "id": f"{target}-{idx}",
                "section": default_section,
                "type": "text",
                "prompt": text,
                "options": [],
                "required": True,
            }
        )
    return result


def _default_staff_auth():
    return {
        "password_hash": generate_password_hash(DEFAULT_STAFF_PASSWORD, method="pbkdf2:sha256"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _default_auth_passwords():
    return {
        "admin_password_hash": generate_password_hash(DEFAULT_ADMIN_PASSWORD, method="pbkdf2:sha256"),
        "board_password_hash": generate_password_hash(DEFAULT_BOARD_PASSWORD, method="pbkdf2:sha256"),
        "clinician_password_hashes": {},
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _get_config(config_key):
    conn = db_conn()
    row = db_execute(conn, "SELECT config_value FROM AppConfig WHERE config_key = ?", (config_key,)).fetchone()
    conn.close()
    if not row:
        return None
    return row["config_value"] if IS_POSTGRES else row["config_value"]


def _set_config(config_key, config_value):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO AppConfig (config_key, config_value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(config_key) DO UPDATE SET
            config_value=excluded.config_value,
            updated_at=excluded.updated_at
        """,
        (config_key, config_value, now_iso),
    )
    conn.commit()
    conn.close()


def _save_staff_auth(payload):
    _set_config("staff_auth", json.dumps(payload, ensure_ascii=True))


def _load_staff_auth():
    raw = _get_config("staff_auth")
    if not raw:
        payload = _default_staff_auth()
        _save_staff_auth(payload)
        return payload
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = _default_staff_auth()
        _save_staff_auth(payload)
        return payload
    if not payload.get("password_hash"):
        payload = _default_staff_auth()
        _save_staff_auth(payload)
    return payload


def _save_auth_passwords(payload):
    _set_config("auth_passwords", json.dumps(payload, ensure_ascii=True))


def _load_auth_passwords():
    raw = _get_config("auth_passwords")
    if not raw:
        payload = _default_auth_passwords()
        _save_auth_passwords(payload)
        return payload
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = _default_auth_passwords()
        _save_auth_passwords(payload)
        return payload
    if not payload.get("admin_password_hash") or not payload.get("board_password_hash"):
        payload = _default_auth_passwords()
        _save_auth_passwords(payload)
        return payload
    if not isinstance(payload.get("clinician_password_hashes"), dict):
        payload["clinician_password_hashes"] = {}
        payload["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_auth_passwords(payload)
    return payload


def _verify_staff_password(candidate):
    payload = _load_staff_auth()
    return check_password_hash(payload.get("password_hash", ""), candidate or "")


def _update_staff_password(new_password):
    payload = _load_staff_auth()
    payload["password_hash"] = generate_password_hash(new_password, method="pbkdf2:sha256")
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_staff_auth(payload)


def _verify_admin_password(candidate):
    payload = _load_auth_passwords()
    return check_password_hash(payload.get("admin_password_hash", ""), candidate or "")


def _verify_board_password(candidate):
    payload = _load_auth_passwords()
    return check_password_hash(payload.get("board_password_hash", ""), candidate or "")


def _verify_clinician_password(clinician_id, candidate):
    payload = _load_auth_passwords()
    hashes = payload.get("clinician_password_hashes") or {}
    stored_hash = hashes.get(clinician_id, "")
    if not stored_hash:
        # Backward-compatible behavior: if no clinician password set yet, allow blank password.
        return not (candidate or "").strip()
    return check_password_hash(stored_hash, candidate or "")


def _update_admin_password(new_password):
    payload = _load_auth_passwords()
    payload["admin_password_hash"] = generate_password_hash(new_password, method="pbkdf2:sha256")
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_auth_passwords(payload)


def _update_board_password(new_password):
    payload = _load_auth_passwords()
    payload["board_password_hash"] = generate_password_hash(new_password, method="pbkdf2:sha256")
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_auth_passwords(payload)


def _update_clinician_password(clinician_id, new_password):
    payload = _load_auth_passwords()
    hashes = payload.get("clinician_password_hashes") or {}
    hashes[clinician_id] = generate_password_hash(new_password, method="pbkdf2:sha256")
    payload["clinician_password_hashes"] = hashes
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_auth_passwords(payload)


def _default_question_bank():
    return {
        "client": _default_question_list(CLIENT_QUESTIONS, "client", "Schedule matching"),
        "clinician": _default_question_list(CLINICIAN_QUESTIONS, "clinician", "Identity & Role"),
    }


def _save_question_bank(bank):
    _set_config("question_bank", json.dumps(bank, ensure_ascii=True))


def _load_question_bank():
    raw = _get_config("question_bank")
    if not raw:
        payload = _default_question_bank()
        _save_question_bank(payload)
        return payload
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = _default_question_bank()
        _save_question_bank(payload)
        return payload

    payload.setdefault("client", [])
    payload.setdefault("clinician", [])
    return payload


def _parse_options(raw):
    if not raw:
        return []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) <= 1:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return lines


def _as_json(value):
    return json.dumps(value or [], ensure_ascii=True)


def _from_json(value, default=None):
    if not value:
        return default if default is not None else []
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default if default is not None else []


def _parse_bool(name):
    return request.form.get(name) == "on"


def _parse_multi(name):
    return [v for v in request.form.getlist(name) if v]


def _parse_single(name, default=""):
    values = [v for v in request.form.getlist(name) if v]
    if values:
        return values[0]
    raw = request.form.get(name)
    if raw:
        return raw
    return default


def _normalize_pref_score(raw_value, default=5):
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return default

    likert_map = {1: 0, 2: 2, 3: 5, 4: 8, 5: 10}
    if value in likert_map:
        return likert_map[value]
    if 0 <= value <= 10:
        return value
    return default


def _parse_csv_or_multi(name):
    raw_values = [v for v in request.form.getlist(name) if v and v.strip()]
    if not raw_values:
        raw_values = [request.form.get(name, "")]
    parsed = []
    for raw in raw_values:
        parsed.extend([v.strip() for v in raw.split(",") if v.strip()])
    return parsed


def _normalize_availability_blocks(values):
    normalized = []
    seen = set()
    for value in values or []:
        token = str(value).strip().lower()
        token = token.replace("weekend_", "saturday_")
        token = token.replace(" ", "_")
        if not token or token in seen:
            continue
        seen.add(token)
        normalized.append(token)
    return normalized


def _parse_client_form():
    intensity = int(request.form.get("intensity", "5") or 5)
    concerns = _parse_multi("concerns")[:3]
    if request.form.get("concern_other"):
        concerns.append(f"other:{request.form.get('concern_other').strip()}")

    experience_needs = _parse_multi("experience_needs")
    if request.form.get("experience_other"):
        experience_needs.append(f"other:{request.form.get('experience_other').strip()}")

    goals = _parse_multi("goals")[:2]
    if request.form.get("goal_other"):
        goals.append(f"other:{request.form.get('goal_other').strip()}")

    spirituality_importance = _parse_single("spirituality_importance", "not important")
    spirituality_initiation = _parse_single("spirituality_initiation", "let me bring it up")
    if spirituality_importance == "not important":
        spirituality_preference = "none"
    elif spirituality_initiation == "you can bring it up":
        spirituality_preference = "actively include if relevant"
    else:
        spirituality_preference = "if i bring it up"

    return {
        "client_name": request.form.get("client_name", "").strip(),
        "client_email": request.form.get("client_email", "").strip(),
        "client_state": request.form.get("client_state", "").strip(),
        "client_city": request.form.get("client_city", "").strip(),
        "format_preference": _parse_single("format_preference", "either"),
        "availability_blocks": _normalize_availability_blocks(_parse_multi("availability_blocks")),
        "language": _parse_single("language", "").strip(),
        "modality_requested": _parse_single("modality_requested", "not sure"),
        "payment_pref": _parse_single("payment_pref", "not sure"),
        "concerns": concerns,
        "intensity": max(0, min(10, intensity)),
        "urgency": "medium",
        "immediate_danger": _parse_single("immediate_danger", "no") == "yes",
        "self_harm": _parse_single("self_harm", "no"),
        "unsafe_home": _parse_single("unsafe_home", "prefer not"),
        "psychosis_like": _parse_single("psychosis_like", "no"),
        "substance_concerns": _parse_single("substance_concerns", "no"),
        "flag_ipv": _parse_single("unsafe_home", "prefer not") == "yes",
        "flag_psychosis": _parse_single("psychosis_like", "no") == "yes",
        "flag_sud": _parse_single("substance_concerns", "no") == "yes",
        "structure_pref": _normalize_pref_score(_parse_single("structure_pref", "3"), 5),
        "directness_pref": _normalize_pref_score(_parse_single("directness_pref", "3"), 5),
        "pace_pref": _normalize_pref_score(_parse_single("pace_pref", "3"), 5),
        "emotion_somatic_pref": _normalize_pref_score(_parse_single("emotion_somatic_pref", "3"), 5),
        "homework_preference": _parse_single("homework_preference", "maybe"),
        "guidance_ratio_pref": _normalize_pref_score(_parse_single("guidance_ratio_pref", "3"), 5),
        "spirituality_preference": spirituality_preference,
        "orientation_feel_preference": _parse_single("orientation_feel_preference", "balanced"),
        "experience_needs": experience_needs,
        "ethnicity": _parse_single("ethnicity", ""),
        "gender_preference": _parse_single("gender_preference", "none"),
        "similar_background_importance": _parse_single("similar_background_importance", "not important"),
        "goals": goals,
        "hidden_q27": _parse_single("hidden_q27", "E"),
        "hidden_q28": _parse_single("hidden_q28", "D"),
        "hidden_q29": _parse_single("hidden_q29", "D"),
    }


def _parse_clinician_form():
    now_iso = datetime.now(timezone.utc).isoformat()
    role = request.form.get("role", "Intern")
    license_type = request.form.get("license_type", "LPC")
    formats = _parse_multi("formats")
    is_intern_track = (role == "Intern") or ("intern" in str(license_type).strip().lower())
    if is_intern_track:
        formats = ["in-person"]

    acuity_level = _parse_single("acuity_comfort_level", "comfortable")
    acuity_map = {
        "experienced": "high",
        "comfortable": "moderate",
        "possible": "low",
        "not a good idea": "low",
    }
    risk_true_levels = {"experienced", "comfortable"}
    risk_suicide_level = _parse_single("risk_suicide_level", "not a good idea")
    risk_ipv_level = _parse_single("risk_ipv_level", "not a good idea")
    risk_sud_level = _parse_single("risk_sud_level", "not a good idea")
    risk_psychosis_level = _parse_single("risk_psychosis_level", "not a good idea")

    name_value = request.form.get("name", "").strip()
    generated_id = _generate_clinician_id(name_value)
    return {
        "clinician_id": generated_id,
        "name": request.form.get("name", "").strip(),
        "role": role,
        "license_type": license_type,
        "start_date": request.form.get("start_date", "").strip() or None,
        "required_hours_per_week": float(request.form.get("required_hours_per_week", "12") or 12),
        "clinician_email": request.form.get("clinician_email", "").strip() or None,
        "clinician_phone": request.form.get("clinician_phone", "").strip() or None,
        "gender_identity": request.form.get("gender_identity", "").strip(),
        "sexual_identity": request.form.get("sexual_identity", "").strip(),
        "legal_states": _parse_csv_or_multi("legal_states"),
        "formats": formats,
        "modalities_offered": _parse_multi("modalities_offered"),
        "languages": (
            _parse_multi("languages")
            + ([request.form.get("languages_other", "").strip()] if request.form.get("languages_other", "").strip() else [])
        ),
        "availability_blocks": _normalize_availability_blocks(_parse_multi("availability_blocks")),
        "payment_options": _parse_multi("payment_options"),
        "age_range_min": int(request.form.get("age_range_min", "0") or 0),
        "age_range_max": int(request.form.get("age_range_max", "120") or 120),
        "exclusions_not_appropriate": _parse_csv_or_multi("exclusions_not_appropriate"),
        "exclusions_notes": request.form.get("exclusions_notes", "").strip(),
        "focus_areas_top": _parse_multi("focus_areas_top")[:8],
        "acuity_comfort": acuity_map.get(acuity_level, "moderate"),
        "risk_suicide": risk_suicide_level in risk_true_levels,
        "risk_ipv": risk_ipv_level in risk_true_levels,
        "risk_sud": risk_sud_level in risk_true_levels,
        "risk_psychosis": risk_psychosis_level in risk_true_levels,
        "trauma_capability": request.form.get("trauma_capability", "not trauma-focused"),
        "trauma_methods": _parse_csv_or_multi("trauma_methods"),
        "structure": _normalize_pref_score(_parse_single("structure", "3"), 5),
        "directness": _normalize_pref_score(_parse_single("directness", "3"), 5),
        "pace": _normalize_pref_score(_parse_single("pace", "3"), 5),
        "emotion_somatic_emphasis": _normalize_pref_score(_parse_single("emotion_somatic_emphasis", "3"), 5),
        "homework_frequency": _normalize_pref_score(_parse_single("homework_frequency", "3"), 5),
        "guidance_ratio": _normalize_pref_score(_parse_single("guidance_ratio", "3"), 5),
        "orientation_feel": request.form.get("orientation_feel", "balanced"),
        "spirituality_integration_stance": request.form.get("spirituality_integration_stance", "client-led only"),
        "experience_tags": _parse_multi("experience_tags"),
        "preferred_total_hours": int(request.form.get("preferred_total_hours", "20") or 20),
        "preferred_in_office_hours_json": {
            "days": _parse_multi("preferred_in_office_days"),
            "window": request.form.get("preferred_in_office_window", "").strip(),
        },
        "preferred_telehealth_hours_json": {
            "days": _parse_multi("preferred_telehealth_days"),
            "window": request.form.get("preferred_telehealth_window", "").strip(),
        },
        "site_supervisor_required": is_intern_track,
        "caseload_current": int(request.form.get("caseload_current", "0") or 0),
        "is_accepting_new_clients": _parse_bool("is_accepting_new_clients"),
        "last_updated": now_iso,
    }


def _generate_clinician_id(name):
    raw = (name or "").strip().lower()
    if not raw:
        return ""
    parts = [part for part in raw.split() if part]
    if not parts:
        return ""
    first_initial = re.sub(r"[^a-z0-9]", "", parts[0])[:1]
    last_name = re.sub(r"[^a-z0-9]", "", parts[-1])
    yy = f"{datetime.now(LOCAL_TZ).year % 100:02d}"
    base = f"{first_initial}{last_name}{yy}"
    return base.translate(str.maketrans({"e": "3", "s": "5", "o": "0"}))


def _upsert_clinician(profile):
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO ClinicianProfiles (
            clinician_id, name, role, license_type, start_date, required_hours_per_week, clinician_email, clinician_phone, is_active, gender_identity, sexual_identity, legal_states, formats, modalities_offered,
            languages, availability_blocks, payment_options, age_range_min, age_range_max,
            exclusions_not_appropriate, exclusions_notes, focus_areas_top, acuity_comfort,
            risk_suicide, risk_ipv, risk_sud, risk_psychosis, trauma_capability, trauma_methods,
            structure, directness, pace, emotion_somatic_emphasis, homework_frequency,
            guidance_ratio, orientation_feel, spirituality_integration_stance, experience_tags,
            preferred_total_hours, preferred_in_office_hours_json, preferred_telehealth_hours_json,
            site_supervisor_required, caseload_current, is_accepting_new_clients, last_updated
        ) VALUES (
            :clinician_id, :name, :role, :license_type, :start_date, :required_hours_per_week, :clinician_email, :clinician_phone, 1, :gender_identity, :sexual_identity, :legal_states, :formats, :modalities_offered,
            :languages, :availability_blocks, :payment_options, :age_range_min, :age_range_max,
            :exclusions_not_appropriate, :exclusions_notes, :focus_areas_top, :acuity_comfort,
            :risk_suicide, :risk_ipv, :risk_sud, :risk_psychosis, :trauma_capability, :trauma_methods,
            :structure, :directness, :pace, :emotion_somatic_emphasis, :homework_frequency,
            :guidance_ratio, :orientation_feel, :spirituality_integration_stance, :experience_tags,
            :preferred_total_hours, :preferred_in_office_hours_json, :preferred_telehealth_hours_json,
            :site_supervisor_required, :caseload_current, :is_accepting_new_clients, :last_updated
        )
        ON CONFLICT(clinician_id) DO UPDATE SET
            name=excluded.name,
            role=excluded.role,
            license_type=excluded.license_type,
            start_date=excluded.start_date,
            required_hours_per_week=excluded.required_hours_per_week,
            clinician_email=excluded.clinician_email,
            clinician_phone=excluded.clinician_phone,
            is_active=1,
            gender_identity=excluded.gender_identity,
            sexual_identity=excluded.sexual_identity,
            legal_states=excluded.legal_states,
            formats=excluded.formats,
            modalities_offered=excluded.modalities_offered,
            languages=excluded.languages,
            availability_blocks=excluded.availability_blocks,
            payment_options=excluded.payment_options,
            age_range_min=excluded.age_range_min,
            age_range_max=excluded.age_range_max,
            exclusions_not_appropriate=excluded.exclusions_not_appropriate,
            exclusions_notes=excluded.exclusions_notes,
            focus_areas_top=excluded.focus_areas_top,
            acuity_comfort=excluded.acuity_comfort,
            risk_suicide=excluded.risk_suicide,
            risk_ipv=excluded.risk_ipv,
            risk_sud=excluded.risk_sud,
            risk_psychosis=excluded.risk_psychosis,
            trauma_capability=excluded.trauma_capability,
            trauma_methods=excluded.trauma_methods,
            structure=excluded.structure,
            directness=excluded.directness,
            pace=excluded.pace,
            emotion_somatic_emphasis=excluded.emotion_somatic_emphasis,
            homework_frequency=excluded.homework_frequency,
            guidance_ratio=excluded.guidance_ratio,
            orientation_feel=excluded.orientation_feel,
            spirituality_integration_stance=excluded.spirituality_integration_stance,
            experience_tags=excluded.experience_tags,
            preferred_total_hours=excluded.preferred_total_hours,
            preferred_in_office_hours_json=excluded.preferred_in_office_hours_json,
            preferred_telehealth_hours_json=excluded.preferred_telehealth_hours_json,
            site_supervisor_required=excluded.site_supervisor_required,
            caseload_current=excluded.caseload_current,
            is_accepting_new_clients=excluded.is_accepting_new_clients,
            last_updated=excluded.last_updated
        """,
        {
            **profile,
            "legal_states": _as_json(profile["legal_states"]),
            "formats": _as_json(profile["formats"]),
            "modalities_offered": _as_json(profile["modalities_offered"]),
            "languages": _as_json(profile["languages"]),
            "availability_blocks": _as_json(profile["availability_blocks"]),
            "payment_options": _as_json(profile["payment_options"]),
            "exclusions_not_appropriate": _as_json(profile["exclusions_not_appropriate"]),
            "focus_areas_top": _as_json(profile["focus_areas_top"]),
            "trauma_methods": _as_json(profile["trauma_methods"]),
            "experience_tags": _as_json(profile["experience_tags"]),
            "preferred_in_office_hours_json": _as_json(profile["preferred_in_office_hours_json"]),
            "preferred_telehealth_hours_json": _as_json(profile["preferred_telehealth_hours_json"]),
            "risk_suicide": int(profile["risk_suicide"]),
            "risk_ipv": int(profile["risk_ipv"]),
            "risk_sud": int(profile["risk_sud"]),
            "risk_psychosis": int(profile["risk_psychosis"]),
            "site_supervisor_required": int(profile["site_supervisor_required"]),
            "is_accepting_new_clients": int(profile["is_accepting_new_clients"]),
        },
    )
    conn.commit()
    conn.close()
    _sync_clinician_in_office_hours(profile)


def _sync_clinician_in_office_hours(profile):
    clinician_id = profile.get("clinician_id")
    prefs = profile.get("preferred_in_office_hours_json") or {}
    days = prefs.get("days") or []
    window = prefs.get("window") or ""
    if "-" in window:
        start_time, end_time = [part.strip() for part in window.split("-", 1)]
    else:
        start_time, end_time = "09:00", "17:00"
    day_map = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }

    locations = _list_locations(include_inactive=False)
    if not clinician_id or not locations:
        return
    target_location_id = _get_staff_settings().get("default_location_id") or locations[0]["id"]
    now_iso = datetime.now(timezone.utc).isoformat()

    conn = db_conn()
    db_execute(conn, "DELETE FROM ClinicianInOfficeHours WHERE clinician_id = ?", (clinician_id,))
    for day in days:
        day_index = day_map.get(str(day).lower())
        if day_index is None:
            continue
        db_execute(
            conn,
            """
            INSERT INTO ClinicianInOfficeHours (
                id, clinician_id, location_id, day_of_week, start_time, end_time, effective_from, effective_to, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
            """,
            (f"coh-{uuid.uuid4().hex[:10]}", clinician_id, target_location_id, day_index, start_time, end_time, now_iso, now_iso),
        )
    conn.commit()
    conn.close()


def _row_to_clinician(row):
    return {
        "clinician_id": row["clinician_id"],
        "name": row["name"],
        "role": row["role"],
        "license_type": row["license_type"] if "license_type" in row.keys() else None,
        "start_date": row["start_date"] if "start_date" in row.keys() else None,
        "required_hours_per_week": float(row["required_hours_per_week"] or 12) if "required_hours_per_week" in row.keys() else 12.0,
        "clinician_email": row["clinician_email"] if "clinician_email" in row.keys() else None,
        "clinician_phone": row["clinician_phone"] if "clinician_phone" in row.keys() else None,
        "is_active": bool(row["is_active"]) if "is_active" in row.keys() else True,
        "gender_identity": row["gender_identity"],
        "sexual_identity": row["sexual_identity"] if "sexual_identity" in row.keys() else "",
        "legal_states": _from_json(row["legal_states"]),
        "formats": _from_json(row["formats"]),
        "modalities_offered": _from_json(row["modalities_offered"]),
        "languages": _from_json(row["languages"]),
        "availability_blocks": _normalize_availability_blocks(_from_json(row["availability_blocks"])),
        "payment_options": _from_json(row["payment_options"]),
        "age_range": {"min": row["age_range_min"], "max": row["age_range_max"]},
        "exclusions_not_appropriate": _from_json(row["exclusions_not_appropriate"]),
        "exclusions_notes": row["exclusions_notes"],
        "focus_areas_top": _from_json(row["focus_areas_top"]),
        "acuity_comfort": row["acuity_comfort"],
        "risk_suicide": bool(row["risk_suicide"]),
        "risk_ipv": bool(row["risk_ipv"]),
        "risk_sud": bool(row["risk_sud"]),
        "risk_psychosis": bool(row["risk_psychosis"]),
        "trauma_capability": row["trauma_capability"],
        "trauma_methods": _from_json(row["trauma_methods"]),
        "structure": row["structure"],
        "directness": row["directness"],
        "pace": row["pace"],
        "emotion_somatic_emphasis": row["emotion_somatic_emphasis"],
        "homework_frequency": row["homework_frequency"],
        "guidance_ratio": row["guidance_ratio"],
        "orientation_feel": row["orientation_feel"],
        "spirituality_integration_stance": row["spirituality_integration_stance"],
        "experience_tags": _from_json(row["experience_tags"]),
        "preferred_total_hours": row["preferred_total_hours"] if "preferred_total_hours" in row.keys() else None,
        "preferred_in_office_hours_json": _from_json(row["preferred_in_office_hours_json"]) if "preferred_in_office_hours_json" in row.keys() else {},
        "preferred_telehealth_hours_json": _from_json(row["preferred_telehealth_hours_json"]) if "preferred_telehealth_hours_json" in row.keys() else {},
        "site_supervisor_required": bool(row["site_supervisor_required"]) if "site_supervisor_required" in row.keys() else False,
        "caseload_current": row["caseload_current"],
        "is_accepting_new_clients": bool(row["is_accepting_new_clients"]),
        "last_updated": row["last_updated"],
    }


def _get_clinicians(include_inactive=False):
    conn = db_conn()
    query = "SELECT * FROM ClinicianProfiles"
    params = ()
    if not include_inactive:
        query += " WHERE is_active = 1"
    query += " ORDER BY LOWER(name) ASC"
    rows = db_execute(conn, query, params).fetchall()
    conn.close()
    return [_row_to_clinician(r) for r in rows]


def _get_language_options():
    languages = {lang for lang in LANGUAGE_OPTIONS}
    for clinician in _get_clinicians():
        for language in clinician.get("languages", []):
            if str(language).strip():
                languages.add(str(language).strip())
    return sorted(languages, key=lambda x: x.lower())


def _save_match_record(intake_id, metadata, ranked, status, notification_status="none"):
    created_at = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO MatchRecords (
            intake_id, created_at, minimal_client_metadata, ranked_matches,
            final_assignment_clinician_id, assignment_status, notification_status, notes_internal
        ) VALUES (?, ?, ?, ?, NULL, ?, ?, NULL)
        ON CONFLICT(intake_id) DO UPDATE SET
            minimal_client_metadata=excluded.minimal_client_metadata,
            ranked_matches=excluded.ranked_matches,
            assignment_status=excluded.assignment_status,
            notification_status=excluded.notification_status
        """,
        (intake_id, created_at, _as_json(metadata), _as_json(ranked), status, notification_status),
    )
    conn.commit()
    conn.close()


def _get_match_record(intake_id):
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM MatchRecords WHERE intake_id = ?", (intake_id,)).fetchone()
    conn.close()
    return row


def _list_match_records():
    conn = db_conn()
    rows = db_execute(conn, "SELECT * FROM MatchRecords ORDER BY created_at DESC").fetchall()
    conn.close()
    result = []
    for r in rows:
        metadata = _from_json(r["minimal_client_metadata"], {})
        ranked = _from_json(r["ranked_matches"], [])
        top = ranked[0] if ranked else None
        result.append(
            {
                "intake_id": r["intake_id"],
                "created_at": r["created_at"],
                "client_state": metadata.get("client_state"),
                "modality": metadata.get("modality_requested"),
                "format": metadata.get("format_preference"),
                "urgency": metadata.get("urgency_level"),
                "acuity_band": metadata.get("acuity_band"),
                "concerns": ", ".join(metadata.get("concern_categories_selected", [])),
                "top_match": top,
                "status": r["assignment_status"],
            }
        )
    return result


def _purge_expired_transient():
    now = datetime.now(timezone.utc)
    conn = db_conn()
    rows = db_execute(conn, "SELECT intake_id, expires_at FROM TransientScreeners").fetchall()
    expired_ids = []
    for row in rows:
        expires_at = datetime.fromisoformat(row["expires_at"])
        if expires_at < now:
            expired_ids.append(row["intake_id"])
    for intake_id in expired_ids:
        db_execute(conn, "DELETE FROM TransientScreeners WHERE intake_id = ?", (intake_id,))
    conn.commit()
    conn.close()


def _save_transient_screener(intake_id, answers, expires_at):
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO TransientScreeners (intake_id, answers_json, expires_at)
        VALUES (?, ?, ?)
        ON CONFLICT(intake_id) DO UPDATE SET
            answers_json=excluded.answers_json,
            expires_at=excluded.expires_at
        """,
        (intake_id, _as_json(answers), expires_at.isoformat()),
    )
    conn.commit()
    conn.close()


def _get_transient_screener(intake_id):
    _purge_expired_transient()
    conn = db_conn()
    row = db_execute(
        conn,
        "SELECT answers_json, expires_at FROM TransientScreeners WHERE intake_id = ?",
        (intake_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "answers": _from_json(row["answers_json"], {}),
        "expires_at": datetime.fromisoformat(row["expires_at"]),
    }


def _log_or_send_email(to_address, subject, body):
    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER")
    smtp_pass = os.getenv("SMTP_PASS")
    from_address = os.getenv("SMTP_FROM", "noreply@alliance.local")

    if smtp_host and smtp_user and smtp_pass:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_address
        msg["To"] = to_address
        msg.set_content(body)
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True

    log_path = os.path.join(BASE_DIR, "notifications.log")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(
            f"[{datetime.now(timezone.utc).isoformat()}] TO={to_address} SUBJECT={subject}\n{body}\n---\n"
        )
    return False


def _send_clinician_screener_thank_you(profile):
    to_email = (profile.get("clinician_email") or "").strip()
    if not to_email:
        return False, "No clinician email provided."
    name = (profile.get("name") or "Clinician").strip()
    subject = "Thank you for completing your clinician screener"
    body = (
        f"Hi {name},\n\n"
        "Thank you for filling out your clinician screener. Your profile has been saved.\n\n"
        "If you need to update your responses, please log in and resubmit your screener.\n\n"
        "Thank you."
    )
    sent = _log_or_send_email(to_email, subject, body)
    return sent, "sent" if sent else "logged"


def _update_record_status(intake_id, status=None, final_clinician_id=None, notification_status=None, notes=None):
    current = _get_match_record(intake_id)
    if not current:
        return False
    new_status = status or current["assignment_status"]
    new_final = final_clinician_id if final_clinician_id is not None else current["final_assignment_clinician_id"]
    new_notification = notification_status or current["notification_status"]
    new_notes = notes if notes is not None else current["notes_internal"]

    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE MatchRecords
        SET assignment_status = ?, final_assignment_clinician_id = ?, notification_status = ?, notes_internal = ?
        WHERE intake_id = ?
        """,
        (new_status, new_final, new_notification, new_notes, intake_id),
    )
    conn.commit()
    conn.close()
    return True


def _ensure_staff_settings():
    conn = db_conn()
    row = db_execute(conn, "SELECT id FROM StaffSettings LIMIT 1").fetchone()
    if not row:
        now_iso = datetime.now(timezone.utc).isoformat()
        db_execute(
            conn,
            """
            INSERT INTO StaffSettings (
                id, room_buffer_minutes, clinician_buffer_minutes, default_location_id,
                prime_start_hour, prime_end_hour, operating_start_hour, operating_end_hour,
                monthly_preference_deadline_day, monthly_preference_deadline_hour,
                monthly_preference_deadline_minute, swap_deadline_day, swap_deadline_hour, swap_deadline_minute,
                operating_hours_json,
                fairness_lookback_months, pto_day_minutes, pto_days_per_year, pto_waiting_period_days,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"settings-{uuid.uuid4().hex[:10]}",
                10,
                0,
                None,
                16,
                19,
                8,
                20,
                20,
                17,
                0,
                25,
                17,
                0,
                _as_json(_default_operating_hours()),
                3,
                480,
                10.0,
                90,
                now_iso,
            ),
        )
    conn.commit()
    conn.close()


def _get_staff_settings():
    _ensure_staff_settings()
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM StaffSettings LIMIT 1").fetchone()
    conn.close()
    operating_hours = _from_json(row["operating_hours_json"]) if "operating_hours_json" in row.keys() else None
    if not isinstance(operating_hours, dict):
        operating_hours = _default_operating_hours()
    return {
        "room_buffer_minutes": int(row["room_buffer_minutes"] or 10),
        "clinician_buffer_minutes": int(row["clinician_buffer_minutes"] or 0),
        "default_location_id": row["default_location_id"],
        "prime_start_hour": int(row["prime_start_hour"] or 16),
        "prime_end_hour": int(row["prime_end_hour"] or 19),
        "operating_start_hour": int(row["operating_start_hour"] or 8),
        "operating_end_hour": int(row["operating_end_hour"] or 20),
        "monthly_preference_deadline_day": int(row["monthly_preference_deadline_day"] or 20),
        "monthly_preference_deadline_hour": int(row["monthly_preference_deadline_hour"] or 17),
        "monthly_preference_deadline_minute": int(row["monthly_preference_deadline_minute"] or 0) if "monthly_preference_deadline_minute" in row.keys() else 0,
        "swap_deadline_day": int(row["swap_deadline_day"] or 25),
        "swap_deadline_hour": int(row["swap_deadline_hour"] or 17),
        "swap_deadline_minute": int(row["swap_deadline_minute"] or 0) if "swap_deadline_minute" in row.keys() else 0,
        "operating_hours_json": operating_hours,
        "fairness_lookback_months": int(row["fairness_lookback_months"] or 3),
        "pto_day_minutes": int(row["pto_day_minutes"] or 480),
        "pto_days_per_year": float(row["pto_days_per_year"] or 10.0),
        "pto_waiting_period_days": int(row["pto_waiting_period_days"] or 90),
        "prime_hours_last_calculated_at": row["prime_hours_last_calculated_at"] if "prime_hours_last_calculated_at" in row.keys() else None,
        "prime_hours_last_calculated_month": row["prime_hours_last_calculated_month"] if "prime_hours_last_calculated_month" in row.keys() else None,
        "prime_hours_last_calculated_by": row["prime_hours_last_calculated_by"] if "prime_hours_last_calculated_by" in row.keys() else None,
        "prime_hours_calc_summary_json": _from_json(row["prime_hours_calc_summary_json"], {}) if "prime_hours_calc_summary_json" in row.keys() else {},
    }


def _to_iso(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_iso(value):
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _utc_naive_to_local_naive(dt_utc_naive):
    if dt_utc_naive is None:
        return None
    aware_utc = dt_utc_naive.replace(tzinfo=timezone.utc)
    return aware_utc.astimezone(LOCAL_TZ).replace(tzinfo=None)


def _local_naive_to_utc_naive(dt_local_naive):
    if dt_local_naive is None:
        return None
    aware_local = dt_local_naive.replace(tzinfo=LOCAL_TZ)
    return aware_local.astimezone(timezone.utc).replace(tzinfo=None)


def _local_input_to_utc_iso(local_input):
    if not local_input:
        return None
    local_naive = datetime.fromisoformat(local_input)
    utc_naive = _local_naive_to_utc_naive(local_naive)
    return utc_naive.isoformat()


def _intervals_overlap(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def _buffered_overlap(a_start, a_end, b_start, b_end, buffer_minutes):
    buffer_delta = timedelta(minutes=max(0, int(buffer_minutes or 0)))
    return _intervals_overlap(
        a_start - buffer_delta,
        a_end + buffer_delta,
        b_start - buffer_delta,
        b_end + buffer_delta,
    )


def _first_of_month(date_obj):
    return date_obj.replace(day=1)


def _next_month_start(date_obj):
    if date_obj.month == 12:
        return date_obj.replace(year=date_obj.year + 1, month=1, day=1)
    return date_obj.replace(month=date_obj.month + 1, day=1)


def _month_string_for_date(date_obj):
    return f"{date_obj.year:04d}-{date_obj.month:02d}"


def _month_start_local(month_str):
    year, month = [int(v) for v in month_str.split("-")]
    return datetime(year, month, 1, 0, 0)


def _month_bounds_local(month_str):
    start_local = _month_start_local(month_str)
    end_local = _next_month_start(start_local)
    return start_local, end_local


def _month_week_starts(month_str):
    start_local, end_local = _month_bounds_local(month_str)
    cursor = start_local - timedelta(days=start_local.weekday())
    weeks = []
    while cursor < end_local:
        weeks.append(cursor)
        cursor += timedelta(days=7)
    return weeks


def _month_from_now(offset_months=1):
    base = _first_of_month(datetime.now(LOCAL_TZ).replace(tzinfo=None))
    year = base.year
    month = base.month + offset_months
    while month > 12:
        month -= 12
        year += 1
    while month < 1:
        month += 12
        year -= 1
    return f"{year:04d}-{month:02d}"


def _shift_month(month_str, offset_months=0):
    base = _month_start_local(month_str)
    year = base.year
    month = base.month + int(offset_months)
    while month > 12:
        month -= 12
        year += 1
    while month < 1:
        month += 12
        year -= 1
    return f"{year:04d}-{month:02d}"


def _day_name_from_weekday(weekday_idx):
    return ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][weekday_idx]


def _monthly_in_office_slot_grid(settings):
    operating = settings.get("operating_hours_json") or {}
    days = [(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday")]
    rows = []
    for day_idx, label in days:
        open_hours = _get_open_hours_for_day(operating.get(str(day_idx), {}))
        rows.append({"day_idx": day_idx, "label": label, "hours": open_hours})
    return rows


def _monthly_in_office_calendar(settings):
    days = [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat")]
    open_lookup = {}
    all_hours = set()
    operating = settings.get("operating_hours_json") or {}
    for day_idx, _ in days:
        open_hours = _get_open_hours_for_day(operating.get(str(day_idx), {}))
        for hour in open_hours:
            open_lookup[f"{day_idx}|{hour}"] = True
            all_hours.add(hour)
    return {
        "day_columns": [{"day_idx": d, "label": lbl} for d, lbl in days],
        "time_rows": sorted(all_hours),
        "open_lookup": open_lookup,
    }


def _parse_in_office_slots(field_name="in_office_slots"):
    slots_by_day = {str(day): [] for day in range(6)}
    for token in request.form.getlist(field_name):
        raw = str(token).strip()
        if "|" not in raw:
            continue
        day_str, hour_str = raw.split("|", 1)
        try:
            day = int(day_str)
            hour = int(hour_str)
        except Exception:
            continue
        if day < 0 or day > 5 or hour < 0 or hour > 23:
            continue
        slots_by_day[str(day)].append(hour)
    for key in list(slots_by_day.keys()):
        slots_by_day[key] = sorted(set(slots_by_day[key]))
    return {"slots_by_day": slots_by_day}


def _slot_selected(pref_slots, day_idx, hour):
    slots_by_day = (pref_slots or {}).get("slots_by_day") or {}
    return int(hour) in [int(v) for v in (slots_by_day.get(str(day_idx)) or [])]


def _count_requested_slots(pref):
    slots_by_day = (pref or {}).get("in_office_availability_json", {}).get("slots_by_day", {})
    total = 0
    for day in range(6):
        total += len(slots_by_day.get(str(day)) or [])
    return total


def _preference_deadline_local(month_str, settings):
    target_start = _month_start_local(month_str)
    previous_month_start = _first_of_month(target_start - timedelta(days=1))
    year = previous_month_start.year
    month = previous_month_start.month
    day = max(1, min(28, int(settings.get("monthly_preference_deadline_day", 20))))
    hour = max(0, min(23, int(settings.get("monthly_preference_deadline_hour", 17))))
    minute = max(0, min(59, int(settings.get("monthly_preference_deadline_minute", 0))))
    return datetime(year, month, day, hour, minute)


def _swap_deadline_local(month_str, settings):
    target_start = _month_start_local(month_str)
    day = max(1, min(28, int(settings.get("swap_deadline_day", 25))))
    hour = max(0, min(23, int(settings.get("swap_deadline_hour", 17))))
    minute = max(0, min(59, int(settings.get("swap_deadline_minute", 0))))
    return datetime(target_start.year, target_start.month, day, hour, minute)


def _is_prime_hour(local_dt, settings):
    if local_dt.weekday() > 4:
        return False
    return int(settings.get("prime_start_hour", 16)) <= local_dt.hour < int(settings.get("prime_end_hour", 19))


def _acquire_job_lock(job_key, run_id, lock_ttl_minutes=20):
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    lock_until = now_utc + timedelta(minutes=lock_ttl_minutes)
    conn = db_conn()
    db_execute(conn, "DELETE FROM JobLocks WHERE lock_until < ?", (now_utc.isoformat(),))
    try:
        db_execute(
            conn,
            "INSERT INTO JobLocks (job_key, run_id, lock_until, created_at) VALUES (?, ?, ?, ?)",
            (job_key, run_id, lock_until.isoformat(), now_utc.isoformat()),
        )
        conn.commit()
        conn.close()
        return True
    except Exception:
        conn.rollback()
        conn.close()
        return False


def _release_job_lock(job_key, run_id):
    conn = db_conn()
    db_execute(conn, "DELETE FROM JobLocks WHERE job_key = ? AND run_id = ?", (job_key, run_id))
    conn.commit()
    conn.close()


def _start_scheduler_run(month, triggered_by, mode):
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO SchedulerRuns (run_id, month, started_at, status, triggered_by, mode, summary_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, month, now_iso, "running", triggered_by, mode, _as_json({})),
    )
    conn.commit()
    conn.close()
    return run_id


def _finish_scheduler_run(run_id, status, summary):
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE SchedulerRuns
        SET completed_at = ?, status = ?, summary_json = ?
        WHERE run_id = ?
        """,
        (datetime.now(timezone.utc).isoformat(), status, _as_json(summary), run_id),
    )
    conn.commit()
    conn.close()


def _get_schedule_month_state(month):
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM ScheduleMonths WHERE month = ?", (month,)).fetchone()
    conn.close()
    if not row:
        return None
    return dict(row)


def _touch_schedule_month(month, **kwargs):
    now_iso = datetime.now(timezone.utc).isoformat()
    current = _get_schedule_month_state(month)
    values = {
        "preferences_locked_at": current["preferences_locked_at"] if current else None,
        "published_at": current["published_at"] if current else None,
        "published_run_id": current["published_run_id"] if current else None,
    }
    values.update(kwargs)
    conn = db_conn()
    if current:
        db_execute(
            conn,
            """
            UPDATE ScheduleMonths
            SET preferences_locked_at = ?, published_at = ?, published_run_id = ?, updated_at = ?
            WHERE month = ?
            """,
            (values["preferences_locked_at"], values["published_at"], values["published_run_id"], now_iso, month),
        )
    else:
        db_execute(
            conn,
            """
            INSERT INTO ScheduleMonths (month, preferences_locked_at, published_at, published_run_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (month, values["preferences_locked_at"], values["published_at"], values["published_run_id"], now_iso, now_iso),
        )
    conn.commit()
    conn.close()


def _is_month_published(month):
    state = _get_schedule_month_state(month)
    return bool(state and state.get("published_at"))


def _is_preferences_locked(month):
    state = _get_schedule_month_state(month)
    return bool(state and state.get("preferences_locked_at"))


def _lock_preferences_for_month(month):
    _touch_schedule_month(month, preferences_locked_at=datetime.now(timezone.utc).isoformat())


def _list_month_preferences(month):
    conn = db_conn()
    rows = db_execute(conn, "SELECT * FROM ClinicianMonthlyPreferences WHERE month = ?", (month,)).fetchall()
    conn.close()
    out = {}
    for row in rows:
        data = dict(row)
        data["unavailable_days"] = _from_json(data.get("unavailable_days"), [])
        data["preferred_days"] = _from_json(data.get("preferred_days"), [])
        data["preferred_time_blocks"] = _from_json(data.get("preferred_time_blocks"), [])
        data["in_office_availability_json"] = _from_json(data.get("in_office_availability_json"), {"slots_by_day": {}})
        data["cannot_work_evenings"] = bool(data.get("cannot_work_evenings"))
        data["cluster_days"] = bool(data.get("cluster_days"))
        data["is_late"] = bool(data.get("is_late"))
        out[data["clinician_id"]] = data
    return out


def _upsert_month_preference(payload):
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO ClinicianMonthlyPreferences (
            pref_id, clinician_id, month, submitted_at, is_late, unavailable_days, cannot_work_evenings,
            max_days_per_week, max_consecutive_hours, preferred_days, preferred_time_blocks, preferred_location_id,
            preferred_room_type, cluster_days, target_hours_per_week, notes, in_office_location_id, in_office_availability_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(clinician_id, month) DO UPDATE SET
            submitted_at=excluded.submitted_at,
            is_late=excluded.is_late,
            unavailable_days=excluded.unavailable_days,
            cannot_work_evenings=excluded.cannot_work_evenings,
            max_days_per_week=excluded.max_days_per_week,
            max_consecutive_hours=excluded.max_consecutive_hours,
            preferred_days=excluded.preferred_days,
            preferred_time_blocks=excluded.preferred_time_blocks,
            preferred_location_id=excluded.preferred_location_id,
            preferred_room_type=excluded.preferred_room_type,
            cluster_days=excluded.cluster_days,
            target_hours_per_week=excluded.target_hours_per_week,
            notes=excluded.notes,
            in_office_location_id=excluded.in_office_location_id,
            in_office_availability_json=excluded.in_office_availability_json
        """,
        (
            payload["pref_id"],
            payload["clinician_id"],
            payload["month"],
            payload["submitted_at"],
            1 if payload.get("is_late") else 0,
            _as_json(payload.get("unavailable_days", [])),
            1 if payload.get("cannot_work_evenings") else 0,
            payload.get("max_days_per_week"),
            payload.get("max_consecutive_hours"),
            _as_json(payload.get("preferred_days", [])),
            _as_json(payload.get("preferred_time_blocks", [])),
            payload.get("preferred_location_id"),
            payload.get("preferred_room_type"),
            1 if payload.get("cluster_days") else 0,
            payload.get("target_hours_per_week"),
            payload.get("notes"),
            payload.get("in_office_location_id"),
            _as_json(payload.get("in_office_availability_json", {"slots_by_day": {}})),
        ),
    )
    conn.commit()
    conn.close()


def _rolling_prime_points(clinician_id, month, lookback_months=3):
    month_start = _month_start_local(month)
    cursor = _first_of_month(month_start)
    months = []
    for _ in range(max(1, lookback_months)):
        cursor = _first_of_month(cursor - timedelta(days=1))
        months.append(_month_string_for_date(cursor))
    conn = db_conn()
    placeholders = ",".join(["?"] * len(months))
    query = f"SELECT SUM(prime_points_assigned) AS total_points FROM FairnessLedger WHERE clinician_id = ? AND month IN ({placeholders})"
    row = db_execute(conn, query, tuple([clinician_id] + months)).fetchone()
    conn.close()
    return float((row["total_points"] if row and row["total_points"] is not None else 0) or 0)


def _save_fairness_for_month(month, prime_hours_map, notes=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    for clinician_id, prime_hours in prime_hours_map.items():
        db_execute(
            conn,
            """
            INSERT INTO FairnessLedger (fairness_id, clinician_id, month, prime_hours_assigned, prime_points_assigned, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(clinician_id, month) DO UPDATE SET
                prime_hours_assigned=excluded.prime_hours_assigned,
                prime_points_assigned=excluded.prime_points_assigned,
                notes=excluded.notes
            """,
            (f"fair-{uuid.uuid4().hex[:10]}", clinician_id, month, float(prime_hours), float(prime_hours), notes, now_iso),
        )
    conn.commit()
    conn.close()


def _pto_balance_minutes(clinician_id):
    conn = db_conn()
    row = db_execute(conn, "SELECT COALESCE(SUM(minutes), 0) AS total FROM PTOLedger WHERE clinician_id = ?", (clinician_id,)).fetchone()
    conn.close()
    return round(float(row["total"] or 0.0), 2)


def _add_pto_ledger_entry(clinician_id, entry_type, minutes, memo, created_by="system", month_ref=None, effective_at=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    effective = effective_at or now_iso
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO PTOLedger (pto_ledger_id, clinician_id, entry_type, minutes, effective_at, month_ref, memo, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (f"pto-{uuid.uuid4().hex[:10]}", clinician_id, entry_type, float(minutes), effective, month_ref, memo, created_by, now_iso),
    )
    conn.commit()
    conn.close()

def _list_locations(include_inactive=True):
    conn = db_conn()
    query = "SELECT * FROM Locations"
    params = ()
    if not include_inactive:
        query += " WHERE is_active = 1"
    query += " ORDER BY name ASC"
    rows = db_execute(conn, query, params).fetchall()
    conn.close()
    return [
        {
            "id": r["id"],
            "nickname": r["nickname"] or r["name"],
            "name": r["name"],
            "address1": r["address1"],
            "address2": r["address2"],
            "city": r["city"],
            "state": r["state"],
            "zip": r["zip"],
            "hours_json": _from_json(r["hours_json"], _default_location_hours()),
            "is_active": bool(r["is_active"]),
        }
        for r in rows
    ]


def _list_room_schedulers(include_inactive=False):
    conn = db_conn()
    query = "SELECT * FROM RoomSchedulers"
    if not include_inactive:
        query += " WHERE is_active = 1"
    query += " ORDER BY LOWER(name) ASC"
    rows = db_execute(conn, query).fetchall()
    conn.close()
    return [
        {
            "scheduler_id": r["scheduler_id"],
            "name": r["name"],
            "email": r["email"],
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def _create_room_scheduler(name, email=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO RoomSchedulers (scheduler_id, name, email, is_active, created_at, updated_at)
        VALUES (?, ?, ?, 1, ?, ?)
        """,
        (f"sched-{uuid.uuid4().hex[:10]}", name.strip(), (email or "").strip() or None, now_iso, now_iso),
    )
    conn.commit()
    conn.close()


def _toggle_room_scheduler_active(scheduler_id, is_active):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE RoomSchedulers SET is_active = ?, updated_at = ? WHERE scheduler_id = ?",
        (1 if is_active else 0, now_iso, scheduler_id),
    )
    conn.commit()
    conn.close()


def _create_location(payload):
    now_iso = datetime.now(timezone.utc).isoformat()
    location_id = f"loc-{uuid.uuid4().hex[:10]}"
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO Locations (
            id, nickname, name, address1, address2, city, state, zip, hours_json, is_active, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (
            location_id,
            payload["nickname"],
            payload["nickname"],
            payload.get("address1"),
            payload.get("address2"),
            payload.get("city"),
            payload.get("state"),
            payload.get("zip"),
            _as_json(payload.get("hours_json") or _default_location_hours()),
            now_iso,
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    _set_office_count_for_location(location_id, payload.get("office_count", 0))


def _rename_location(location_id, nickname):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE Locations SET nickname = ?, name = ?, updated_at = ? WHERE id = ?",
        (nickname, nickname, now_iso, location_id),
    )
    conn.commit()
    conn.close()


def _remove_location(location_id):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE Locations SET is_active = ?, updated_at = ? WHERE id = ?",
        (0, now_iso, location_id),
    )
    conn.commit()
    conn.close()


def _delete_archived_location(location_id):
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM Locations WHERE id = ?", (location_id,)).fetchone()
    if not row:
        conn.close()
        return False, "Location not found."
    if bool(row["is_active"]):
        conn.close()
        return False, "Only archived locations can be deleted."

    event_row = db_execute(
        conn,
        "SELECT id FROM ScheduleEvents WHERE location_id = ? LIMIT 1",
        (location_id,),
    ).fetchone()
    if event_row:
        conn.close()
        return False, "Cannot delete archived location with schedule history. Keep it archived."

    db_execute(conn, "DELETE FROM ClinicianInOfficeHours WHERE location_id = ?", (location_id,))
    db_execute(conn, "DELETE FROM Offices WHERE location_id = ?", (location_id,))
    db_execute(
        conn,
        """
        UPDATE StaffSettings
        SET default_location_id = CASE WHEN default_location_id = ? THEN NULL ELSE default_location_id END
        """,
        (location_id,),
    )
    db_execute(conn, "DELETE FROM Locations WHERE id = ?", (location_id,))
    conn.commit()
    conn.close()
    return True, "Archived location deleted."


def _update_location_details(location_id, payload):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE Locations
        SET address1 = ?, address2 = ?, city = ?, state = ?, zip = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            payload.get("address1"),
            payload.get("address2"),
            payload.get("city"),
            payload.get("state"),
            payload.get("zip"),
            now_iso,
            location_id,
        ),
    )
    conn.commit()
    conn.close()


def _update_location_hours(location_id, hours_json):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE Locations SET hours_json = ?, updated_at = ? WHERE id = ?",
        (_as_json(hours_json), now_iso, location_id),
    )
    conn.commit()
    conn.close()


def _ensure_default_location_seed():
    locations = _list_locations(include_inactive=True)
    if locations:
        return
    payload = {
        "nickname": "Spring St",
        "address1": "850 S Spring St",
        "address2": "Suite B",
        "city": "Springfield",
        "state": "IL",
        "zip": "82829",
        "hours_json": _default_location_hours(),
        "office_count": 3,
    }
    _create_location(payload)


def _list_offices_for_location(location_id):
    conn = db_conn()
    rows = db_execute(conn, "SELECT * FROM Offices WHERE location_id = ? ORDER BY name ASC", (location_id,)).fetchall()
    conn.close()
    return [
        {
            "id": r["id"],
            "location_id": r["location_id"],
            "name": r["name"],
            "nickname": (r["nickname"] or r["name"]),
            "room_type": r["room_type"],
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def _set_office_count_for_location(location_id, active_count):
    active_count = max(0, int(active_count))
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    existing = db_execute(conn, "SELECT * FROM Offices WHERE location_id = ? ORDER BY created_at ASC", (location_id,)).fetchall()
    needed = max(0, active_count - len(existing))
    for i in range(needed):
        office_id = f"office-{uuid.uuid4().hex[:10]}"
        db_execute(
            conn,
            """
            INSERT INTO Offices (id, location_id, name, room_type, is_active, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (office_id, location_id, f"Office {len(existing) + i + 1}", "standard", now_iso, now_iso),
        )
        db_execute(
            conn,
            "UPDATE Offices SET nickname = COALESCE(nickname, name) WHERE id = ?",
            (office_id,),
        )
    all_rows = db_execute(conn, "SELECT * FROM Offices WHERE location_id = ? ORDER BY created_at ASC", (location_id,)).fetchall()
    for idx, row in enumerate(all_rows):
        db_execute(
            conn,
            "UPDATE Offices SET is_active = ?, updated_at = ? WHERE id = ?",
            (1 if idx < active_count else 0, now_iso, row["id"]),
        )
    conn.commit()
    conn.close()


def _rename_office(office_id, name):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE Offices SET name = ?, nickname = COALESCE(nickname, ?), updated_at = ? WHERE id = ?",
        (name, name, now_iso, office_id),
    )
    conn.commit()
    conn.close()


def _rename_office_nickname(office_id, nickname):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(conn, "UPDATE Offices SET nickname = ?, updated_at = ? WHERE id = ?", (nickname, now_iso, office_id))
    conn.commit()
    conn.close()


def _toggle_office_active(office_id, is_active):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(conn, "UPDATE Offices SET is_active = ?, updated_at = ? WHERE id = ?", (1 if is_active else 0, now_iso, office_id))
    conn.commit()
    conn.close()


def _set_office_room_type(office_id, room_type):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(conn, "UPDATE Offices SET room_type = ?, updated_at = ? WHERE id = ?", (room_type, now_iso, office_id))
    conn.commit()
    conn.close()


def _find_office_conflicts(office_id, start_at, end_at, exclude_event_id=None):
    settings = _get_staff_settings()
    buffer_minutes = settings["room_buffer_minutes"]
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT * FROM ScheduleEvents
        WHERE office_id = ? AND status = 'scheduled'
        """,
        (office_id,),
    ).fetchall()
    conn.close()
    conflicts = []
    for row in rows:
        if exclude_event_id and row["id"] == exclude_event_id:
            continue
        row_start = _parse_iso(row["start_at_utc"])
        row_end = _parse_iso(row["end_at_utc"])
        if _buffered_overlap(start_at, end_at, row_start, row_end, buffer_minutes):
            conflicts.append(row)
    return conflicts


def _list_schedule_events(start_at=None, end_at=None):
    query = "SELECT * FROM ScheduleEvents WHERE status = 'scheduled'"
    params = []
    if start_at is not None:
        query += " AND end_at_utc > ?"
        params.append(_to_iso(start_at))
    if end_at is not None:
        query += " AND start_at_utc < ?"
        params.append(_to_iso(end_at))
    query += " ORDER BY start_at_utc ASC"
    conn = db_conn()
    rows = db_execute(conn, query, tuple(params)).fetchall()
    conn.close()
    locations = {loc["id"]: loc for loc in _list_locations(include_inactive=True)}
    clinicians = {c["clinician_id"]: c for c in _get_clinicians(include_inactive=True)}
    schedulers = {s["scheduler_id"]: s for s in _list_room_schedulers(include_inactive=True)}
    offices_by_id = {}
    for loc in _list_locations(include_inactive=True):
        for office in _list_offices_for_location(loc["id"]):
            offices_by_id[office["id"]] = office
    result = []
    for r in rows:
        start_utc = _parse_iso(r["start_at_utc"])
        end_utc = _parse_iso(r["end_at_utc"])
        start_local = _utc_naive_to_local_naive(start_utc)
        end_local = _utc_naive_to_local_naive(end_utc)
        result.append(
            {
                "id": r["id"],
                "event_type": r["event_type"],
                "session_format": r["session_format"],
                "clinician_id": r["clinician_id"],
                "clinician_name": (
                    clinicians.get(r["clinician_id"], {}).get("name")
                    or schedulers.get(r["clinician_id"], {}).get("name")
                ) if r["clinician_id"] else None,
                "client_ref": r["client_ref"],
                "location_id": r["location_id"],
                "location_name": locations.get(r["location_id"], {}).get("name", "Unknown"),
                "office_id": r["office_id"],
                "office_name": offices_by_id.get(r["office_id"], {}).get("name") if r["office_id"] else None,
                "start_at_utc": r["start_at_utc"],
                "end_at_utc": r["end_at_utc"],
                "start_at_local": start_local.strftime("%Y-%m-%d %H:%M") if start_local else "",
                "end_at_local": end_local.strftime("%Y-%m-%d %H:%M") if end_local else "",
                "start_display": _format_local_display(start_local),
                "end_display": _format_local_display(end_local),
                "title": r["title"],
                "status": r["status"],
                "source": r["source"] if "source" in r.keys() else None,
                "locked": bool(r["locked"]) if "locked" in r.keys() else False,
                "out_of_office_flag": bool(r["out_of_office_flag"]) if "out_of_office_flag" in r.keys() else False,
                "out_of_office_reason": r["out_of_office_reason"] if "out_of_office_reason" in r.keys() else None,
                "out_of_office_override": bool(r["out_of_office_override"]) if "out_of_office_override" in r.keys() else False,
            }
        )
    return result


def _parse_hhmm(value):
    try:
        hours, minutes = value.split(":")
        return int(hours), int(minutes)
    except Exception:
        return 9, 0


def _get_open_hours_for_day(hours_cfg):
    if not isinstance(hours_cfg, dict):
        return []
    explicit = hours_cfg.get("open_hours")
    if isinstance(explicit, list):
        valid = sorted({int(h) for h in explicit if isinstance(h, int) or (isinstance(h, str) and h.isdigit())})
        return [h for h in valid if 0 <= h <= 23]
    if hours_cfg.get("closed"):
        return []
    open_h, _ = _parse_hhmm(hours_cfg.get("open", "09:00"))
    close_h, _ = _parse_hhmm(hours_cfg.get("close", "17:00"))
    if close_h <= open_h:
        return []
    return list(range(max(0, open_h), min(24, close_h)))


def _day_open_hours_from_settings(day_local, settings):
    hours_cfg = (settings.get("operating_hours_json") or {}).get(str(day_local.weekday()), {})
    return _get_open_hours_for_day(hours_cfg)


def _weekday_key_for_hours(dt):
    # Python weekday: Mon=0..Sun=6, our hours_json uses same ordering.
    return str(dt.weekday())


def _start_of_week(date_value):
    return date_value - timedelta(days=date_value.weekday())


def _initials_from_name(name):
    if not name:
        return ""
    parts = [part for part in str(name).strip().split() if part]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0][:2].upper()
    return f"{parts[0][0]}{parts[-1][0]}".upper()


def _build_office_chart(location_id, week_span=1, start_monday=None, selected_office_ids=None):
    locations = {loc["id"]: loc for loc in _list_locations(include_inactive=True)}
    location = locations.get(location_id)
    if not location:
        return {"columns": [], "rows": [], "report": {}}

    if start_monday is None:
        start_monday = _start_of_week(datetime.utcnow().date())
    end_date = start_monday + timedelta(days=(7 * week_span))

    offices = [office for office in _list_offices_for_location(location_id) if office["is_active"]]
    if selected_office_ids:
        allowed = set(selected_office_ids)
        offices = [office for office in offices if office["id"] in allowed]
    events = _list_schedule_events(
        start_at=datetime.combine(start_monday, datetime.min.time()),
        end_at=datetime.combine(end_date, datetime.min.time()),
    )
    events = [event for event in events if event["location_id"] == location_id and event["office_id"]]
    if selected_office_ids:
        allowed = set(selected_office_ids)
        events = [event for event in events if event["office_id"] in allowed]

    columns = []
    for day_offset in range(7 * week_span):
        day = start_monday + timedelta(days=day_offset)
        if day.weekday() == 6:
            continue
        columns.append(day)

    rows = []
    time_axis = []
    axis_built = False
    used_counts = {"session": 0, "supervision": 0, "group": 0, "hold": 0, "meeting": 0}
    total_slots = 0
    used_slots = 0
    open_hours_by_day = {}
    all_open_hours = set()
    day_label_map = {0: "M", 1: "T", 2: "W", 3: "Th", 4: "F", 5: "S"}
    day_columns = []

    for day in columns:
        day_key = day.isoformat()
        hours_cfg = location["hours_json"].get(_weekday_key_for_hours(day), {})
        open_hours = _get_open_hours_for_day(hours_cfg)
        open_hours_by_day[day_key] = open_hours
        for hour in open_hours:
            all_open_hours.add(hour)
        day_columns.append(
            {
                "date": day,
                "day_key": day_key,
                "label": day_label_map.get(day.weekday(), day.strftime("%a")),
                "title": day.strftime("%a %m/%d"),
            }
        )

    for office in offices:
        office_row = {"office": office, "cells": []}
        for day in columns:
            hours_cfg = location["hours_json"].get(_weekday_key_for_hours(day), {})
            day_open_hours = _get_open_hours_for_day(hours_cfg)
            if not day_open_hours:
                continue
            for open_hour in day_open_hours:
                cursor = datetime(day.year, day.month, day.day, open_hour, 0)
                slot_end = cursor + timedelta(minutes=60)
                matching_event = None
                for event in events:
                    if event["office_id"] != office["id"]:
                        continue
                    event_start = _utc_naive_to_local_naive(_parse_iso(event["start_at_utc"]))
                    event_end = _utc_naive_to_local_naive(_parse_iso(event["end_at_utc"]))
                    if _intervals_overlap(cursor, slot_end, event_start, event_end):
                        matching_event = event
                        break
                status = matching_event["event_type"] if matching_event else "available"
                initials = _initials_from_name(matching_event["clinician_name"]) if matching_event else ""
                total_slots += 1
                if status != "available":
                    used_slots += 1
                    if status in used_counts:
                        used_counts[status] += 1
                office_row["cells"].append(
                    {
                        "label": f"{day.strftime('%a %m/%d')} {cursor.strftime('%H:%M')}",
                        "axis_label": (
                            f"{day.strftime('%a %m/%d')} {cursor.strftime('%H:%M')}"
                            if open_hour == day_open_hours[0]
                            else cursor.strftime("%H:%M")
                        ),
                        "status": status,
                        "initials": initials,
                    }
                )
                if not axis_built:
                    time_axis.append(
                        {
                            "axis_label": (
                                f"{day.strftime('%a %m/%d')} {cursor.strftime('%H:%M')}"
                                if open_hour == day_open_hours[0]
                                else cursor.strftime("%H:%M")
                            )
                        }
                    )
        axis_built = True
        rows.append(office_row)

    time_rows = sorted(all_open_hours)
    office_groups = []
    for office in offices:
        cell_map = {}
        for day_info in day_columns:
            day = day_info["date"]
            day_key = day_info["day_key"]
            open_hours = open_hours_by_day.get(day_key, [])
            for hour in time_rows:
                key = f"{day_key}|{hour}"
                if hour not in open_hours:
                    cell_map[key] = {"status": "closed", "initials": "", "label": f"{day_info['title']} {hour:02d}:00 closed"}
                    continue
                slot_start = datetime(day.year, day.month, day.day, hour, 0)
                slot_end = slot_start + timedelta(minutes=60)
                matching_event = None
                for event in events:
                    if event["office_id"] != office["id"]:
                        continue
                    event_start = _utc_naive_to_local_naive(_parse_iso(event["start_at_utc"]))
                    event_end = _utc_naive_to_local_naive(_parse_iso(event["end_at_utc"]))
                    if _intervals_overlap(slot_start, slot_end, event_start, event_end):
                        matching_event = event
                        break
                status = matching_event["event_type"] if matching_event else "available"
                initials = _initials_from_name(matching_event["clinician_name"]) if matching_event else ""
                cell_map[key] = {
                    "status": status,
                    "initials": initials,
                    "label": f"{day_info['title']} {hour:02d}:00",
                }
        office_groups.append({"office": office, "cells": cell_map})

    available_slots = max(0, total_slots - used_slots)
    report = {
        "total_slots": total_slots,
        "used_slots": used_slots,
        "available_slots": available_slots,
        "used_pct": round((used_slots / total_slots) * 100, 1) if total_slots else 0,
        "available_pct": round((available_slots / total_slots) * 100, 1) if total_slots else 0,
        "by_type_pct": {
            key: round((value / total_slots) * 100, 1) if total_slots else 0
            for key, value in used_counts.items()
        },
    }
    return {
        "columns": columns,
        "rows": rows,
        "report": report,
        "time_axis": time_axis,
        "office_grid": {
            "day_columns": day_columns,
            "time_rows": time_rows,
            "offices": office_groups,
        },
    }


def _create_schedule_event(payload):
    now_iso = datetime.now(timezone.utc).isoformat()
    event_id = f"event-{uuid.uuid4().hex[:10]}"
    out_of_office_flag = int(bool(payload.get("out_of_office_flag")))
    out_of_office_override = int(bool(payload.get("out_of_office_override")))
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO ScheduleEvents (
            id, event_type, clinician_id, session_format, client_ref, location_id, office_id,
            start_at_utc, end_at_utc, status, title, notes, out_of_office_flag, out_of_office_override,
            out_of_office_override_by_user_id, out_of_office_override_at, out_of_office_reason, source, locked, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            payload.get("event_type", "session"),
            payload.get("clinician_id"),
            payload.get("session_format"),
            payload.get("client_ref"),
            payload.get("location_id"),
            payload.get("office_id"),
            payload["start_at_utc"],
            payload["end_at_utc"],
            payload.get("title"),
            payload.get("notes"),
            out_of_office_flag,
            out_of_office_override,
            "staff" if out_of_office_override else None,
            now_iso if out_of_office_override else None,
            payload.get("out_of_office_reason"),
            payload.get("source", "manual_staff"),
            1 if payload.get("locked") else 0,
            now_iso,
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    return event_id


def _hhmm_to_minutes(value):
    try:
        hh, mm = value.split(":")
        return (int(hh) * 60) + int(mm)
    except Exception:
        return 0


def _is_event_contained_in_blocks(event_start_min, event_end_min, blocks):
    for block in blocks:
        block_start_min = _hhmm_to_minutes(block.get("start_time", "00:00"))
        block_end_min = _hhmm_to_minutes(block.get("end_time", "00:00"))
        if event_start_min >= block_start_min and event_end_min <= block_end_min:
            return True
    return False


def is_clinician_scheduled_in_office(clinician_id, location_id, start_at_utc, end_at_utc):
    if not clinician_id:
        return False, "No clinician assigned."
    start_local = _utc_naive_to_local_naive(start_at_utc)
    end_local = _utc_naive_to_local_naive(end_at_utc)
    if start_local.date() != end_local.date():
        return False, "In-person event crosses midnight local time."

    day_of_week = start_local.weekday()
    event_start_min = start_local.hour * 60 + start_local.minute
    event_end_min = end_local.hour * 60 + end_local.minute
    if event_end_min <= event_start_min:
        return False, "Invalid event time range."

    conn = db_conn()
    month_str = _month_string_for_date(start_local.date())
    month_start_local, month_end_local = _month_bounds_local(month_str)
    month_start_utc = _local_naive_to_utc_naive(month_start_local).isoformat()
    month_end_utc = _local_naive_to_utc_naive(month_end_local).isoformat()
    generated_rows = db_execute(
        conn,
        """
        SELECT * FROM ScheduleEvents
        WHERE status = 'scheduled'
          AND clinician_id = ?
          AND location_id = ?
          AND event_type = 'in_office_block'
          AND start_at_utc < ?
          AND end_at_utc > ?
        """,
        (clinician_id, location_id, month_end_utc, month_start_utc),
    ).fetchall()
    if generated_rows:
        for row in generated_rows:
            block_start = _parse_iso(row["start_at_utc"])
            block_end = _parse_iso(row["end_at_utc"])
            if start_at_utc >= block_start and end_at_utc <= block_end:
                conn.close()
                return True, "Covered by generated in-office block."
        conn.close()
        return False, "Outside generated in-office blocks for this month."

    rows = db_execute(
        conn,
        """
        SELECT * FROM ClinicianInOfficeHours
        WHERE clinician_id = ? AND location_id = ? AND day_of_week = ?
        """,
        (clinician_id, location_id, day_of_week),
    ).fetchall()
    conn.close()

    if not rows:
        return False, "Clinician has no in-office block at this location/day."

    valid_blocks = []
    for row in rows:
        if row["effective_from"]:
            if start_local.date() < _parse_iso(row["effective_from"]).date():
                continue
        if row["effective_to"]:
            if start_local.date() > _parse_iso(row["effective_to"]).date():
                continue
        valid_blocks.append({"start_time": row["start_time"], "end_time": row["end_time"]})
    if _is_event_contained_in_blocks(event_start_min, event_end_min, valid_blocks):
        return True, "Covered by clinician in-office schedule."

    return False, "No in-office block fully covers this event."


def _record_override_audit(event_id, note):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO OfficeOverrideAudit (id, event_id, override_type, staff_user_id, created_at, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (f"audit-{uuid.uuid4().hex[:10]}", event_id, "OUT_OF_OFFICE_HOURS", "staff", now_iso, note),
    )
    conn.commit()
    conn.close()


def _upsert_client_directory(intake_id, client_name, client_email):
    if not intake_id:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    existing = db_execute(conn, "SELECT id FROM ClientDirectory WHERE intake_id = ?", (intake_id,)).fetchone()
    if existing:
        db_execute(
            conn,
            """
            UPDATE ClientDirectory
            SET client_name = COALESCE(NULLIF(?, ''), client_name),
                client_email = COALESCE(NULLIF(?, ''), client_email),
                updated_at = ?
            WHERE intake_id = ?
            """,
            (client_name or "", client_email or "", now_iso, intake_id),
        )
    else:
        db_execute(
            conn,
            """
            INSERT INTO ClientDirectory (id, intake_id, client_name, client_email, is_active, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (f"client-{uuid.uuid4().hex[:10]}", intake_id, client_name or None, client_email or None, now_iso, now_iso),
        )
    conn.commit()
    conn.close()


def _list_client_directory():
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT * FROM ClientDirectory
        WHERE is_active = 1
        ORDER BY LOWER(COALESCE(client_name, intake_id)) ASC
        """,
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def _assign_office_to_event(event_id, office_id, override_out_of_office=False, override_note=""):
    conn = db_conn()
    event_row = db_execute(conn, "SELECT * FROM ScheduleEvents WHERE id = ?", (event_id,)).fetchone()
    office_row = db_execute(conn, "SELECT * FROM Offices WHERE id = ?", (office_id,)).fetchone()
    conn.close()
    if not event_row or not office_row:
        return False, "Event or office not found."
    if not bool(office_row["is_active"]):
        return False, "Office is inactive."
    if office_row["location_id"] != event_row["location_id"]:
        return False, "Office is not in selected location."
    if event_row["event_type"] == "session" and event_row["clinician_id"]:
        covered, reason = is_clinician_scheduled_in_office(
            event_row["clinician_id"],
            event_row["location_id"],
            _parse_iso(event_row["start_at_utc"]),
            _parse_iso(event_row["end_at_utc"]),
        )
        if not covered and not override_out_of_office:
            return False, f"Clinician not scheduled in-office: {reason}. Check override to continue."

    conflicts = _find_office_conflicts(
        office_id=office_id,
        start_at=_parse_iso(event_row["start_at_utc"]),
        end_at=_parse_iso(event_row["end_at_utc"]),
        exclude_event_id=event_id,
    )
    if conflicts:
        first = conflicts[0]
        return False, f"Conflict with {first['id']} from {first['start_at_utc']} to {first['end_at_utc']}."

    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE ScheduleEvents
        SET office_id = ?, updated_at = ?, out_of_office_flag = ?, out_of_office_override = ?,
            out_of_office_override_by_user_id = ?, out_of_office_override_at = ?, out_of_office_reason = ?
        WHERE id = ?
        """,
        (
            office_id,
            now_iso,
            0 if event_row["event_type"] != "session" or not event_row["clinician_id"] else 1 if not is_clinician_scheduled_in_office(
                event_row["clinician_id"],
                event_row["location_id"],
                _parse_iso(event_row["start_at_utc"]),
                _parse_iso(event_row["end_at_utc"]),
            )[0] else 0,
            1 if override_out_of_office else 0,
            "staff" if override_out_of_office else None,
            now_iso if override_out_of_office else None,
            override_note or None,
            event_id,
        ),
    )
    conn.commit()
    conn.close()
    if override_out_of_office:
        _record_override_audit(event_id, override_note or "Out-of-office override during office assignment.")
    return True, "Office assigned."


def _unlock_schedule_event(event_id, note=""):
    conn = db_conn()
    row = db_execute(conn, "SELECT id, locked FROM ScheduleEvents WHERE id = ?", (event_id,)).fetchone()
    if not row:
        conn.close()
        return False
    db_execute(
        conn,
        "UPDATE ScheduleEvents SET locked = 0, updated_at = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), event_id),
    )
    conn.commit()
    conn.close()
    _record_override_audit(event_id, note or "Staff unlocked a locked schedule event.")
    return True


def _auto_assign_rooms(location_id, range_start_utc, range_end_utc, dry_run=False):
    room_buffer = _get_staff_settings()["room_buffer_minutes"]
    offices = [office for office in _list_offices_for_location(location_id) if office["is_active"]]
    if not offices:
        return {
            "assigned": [],
            "unassigned": [{"eventId": None, "reason": "No active offices"}],
            "stats": {"considered": 0, "assignedCount": 0, "unassignedCount": 0},
        }

    all_events = _list_schedule_events(start_at=range_start_utc, end_at=range_end_utc)
    candidates = [
        event for event in all_events
        if event["status"] == "scheduled"
        and event["location_id"] == location_id
        and event["event_type"] == "session"
        and event.get("session_format", "in_person") in {"in_person", None, ""}
        and not event["office_id"]
    ]
    candidates.sort(
        key=lambda event: (
            _parse_iso(event["start_at_utc"]),
            -int((_parse_iso(event["end_at_utc"]) - _parse_iso(event["start_at_utc"])).total_seconds()),
            event["id"],
        )
    )

    active_office_ids = {office["id"] for office in offices}
    day_counts = {}
    for office_id in active_office_ids:
        day_counts[office_id] = {}
    for event in all_events:
        if event["office_id"] in active_office_ids:
            local_start = _utc_naive_to_local_naive(_parse_iso(event["start_at_utc"]))
            day_key = local_start.date().isoformat()
            day_counts[event["office_id"]][day_key] = day_counts[event["office_id"]].get(day_key, 0) + 1

    planned_by_office = {office["id"]: [] for office in offices}
    assigned = []
    unassigned = []

    for event in candidates:
        event_start = _parse_iso(event["start_at_utc"])
        event_end = _parse_iso(event["end_at_utc"])
        day_key = _utc_naive_to_local_naive(event_start).date().isoformat()
        available_offices = []

        for office in offices:
            office_id = office["id"]
            conflicts = _find_office_conflicts(office_id, event_start, event_end)
            if conflicts:
                continue
            has_planned_conflict = False
            for plan in planned_by_office[office_id]:
                if _buffered_overlap(event_start, event_end, plan["start"], plan["end"], room_buffer):
                    has_planned_conflict = True
                    break
            if has_planned_conflict:
                continue
            available_offices.append(office)

        if not available_offices:
            unassigned.append({"eventId": event["id"], "reason": "No rooms available"})
            continue

        available_offices.sort(
            key=lambda office: (
                day_counts[office["id"]].get(day_key, 0),
                office["name"],
                office["id"],
            )
        )
        selected = available_offices[0]
        selected_office_id = selected["id"]

        # Race-safe recheck before write
        conflicts_now = _find_office_conflicts(selected_office_id, event_start, event_end)
        if conflicts_now:
            fallback = None
            for office in available_offices[1:]:
                if not _find_office_conflicts(office["id"], event_start, event_end):
                    fallback = office
                    break
            if fallback is None:
                unassigned.append({"eventId": event["id"], "reason": "No rooms available (concurrent update)"})
                continue
            selected = fallback
            selected_office_id = selected["id"]

        planned_by_office[selected_office_id].append({"start": event_start, "end": event_end, "eventId": event["id"]})
        day_counts[selected_office_id][day_key] = day_counts[selected_office_id].get(day_key, 0) + 1
        assigned.append({"eventId": event["id"], "officeId": selected_office_id, "officeName": selected["name"]})

        if not dry_run:
            now_iso = datetime.now(timezone.utc).isoformat()
            conn = db_conn()
            db_execute(
                conn,
                "UPDATE ScheduleEvents SET office_id = ?, updated_at = ? WHERE id = ?",
                (selected_office_id, now_iso, event["id"]),
            )
            conn.commit()
            conn.close()

    return {
        "assigned": assigned,
        "unassigned": unassigned,
        "stats": {
            "considered": len(candidates),
            "assignedCount": len(assigned),
            "unassignedCount": len(unassigned),
        },
    }


def _clinician_has_event_conflict(clinician_id, start_utc, end_utc, month_start_utc, month_end_utc, planned_events):
    all_events = _list_schedule_events(start_at=month_start_utc, end_at=month_end_utc)
    for event in all_events:
        if event.get("status") != "scheduled":
            continue
        if event.get("clinician_id") != clinician_id:
            continue
        ev_start = _parse_iso(event["start_at_utc"])
        ev_end = _parse_iso(event["end_at_utc"])
        if _intervals_overlap(start_utc, end_utc, ev_start, ev_end):
            return True
    for event in planned_events:
        if event.get("clinician_id") != clinician_id:
            continue
        if _intervals_overlap(start_utc, end_utc, event["start_at_utc"], event["end_at_utc"]):
            return True
    return False


def _pto_blocks_for_clinician(clinician_id, month_start_utc, month_end_utc):
    blocks = []
    all_events = _list_schedule_events(start_at=month_start_utc, end_at=month_end_utc)
    for event in all_events:
        if event.get("status") != "scheduled":
            continue
        if event.get("clinician_id") != clinician_id:
            continue
        if event.get("event_type") != "PTO":
            continue
        blocks.append((_parse_iso(event["start_at_utc"]), _parse_iso(event["end_at_utc"])))
    return blocks


def _default_preference_for_clinician(clinician_id, month):
    return {
        "pref_id": f"pref-{uuid.uuid4().hex[:10]}",
        "clinician_id": clinician_id,
        "month": month,
        "submitted_at": "",
        "is_late": True,
        "unavailable_days": [],
        "cannot_work_evenings": False,
        "max_days_per_week": None,
        "max_consecutive_hours": None,
        "preferred_days": [],
        "preferred_time_blocks": ["morning", "afternoon", "evening"],
        "preferred_location_id": None,
        "preferred_room_type": None,
        "cluster_days": False,
        "target_hours_per_week": None,
        "notes": None,
        "in_office_location_id": None,
        "in_office_availability_json": {"slots_by_day": {}},
    }


def _hour_block_name(hour):
    if hour < 12:
        return "morning"
    if hour < 16:
        return "afternoon"
    return "evening"


def _preference_day_score(preferred_days, weekday_name):
    if not preferred_days:
        return 0
    preferred = [str(v).strip().lower() for v in preferred_days]
    if weekday_name not in preferred:
        return 0
    idx = preferred.index(weekday_name)
    return max(0, 5 - idx)


def _preference_time_score(preferred_blocks, hour):
    if not preferred_blocks:
        return 0
    block = _hour_block_name(hour)
    ranked = [str(v).strip().lower() for v in preferred_blocks]
    if block not in ranked:
        return 0
    idx = ranked.index(block)
    return max(0, 4 - idx)


def _eligible_for_pto(clinician):
    start_date = clinician.get("start_date")
    if not start_date:
        return False, None
    dt = datetime.fromisoformat(start_date.replace("Z", "+00:00")).replace(tzinfo=None)
    settings = _get_staff_settings()
    eligible_at = dt + timedelta(days=int(settings.get("pto_waiting_period_days", 90)))
    return datetime.now(timezone.utc).replace(tzinfo=None) >= eligible_at, eligible_at


def _daily_pto_accrual_rate_minutes(settings):
    # Typical counseling ops assumption: 5 workdays/week * 52 weeks = 260 workdays/year.
    # With defaults (480 minutes/day and 10 days/year), this yields 18.46 minutes/day.
    return round((float(settings.get("pto_day_minutes", 480)) * float(settings.get("pto_days_per_year", 10.0))) / 260.0, 2)


def _run_pto_daily_accrual(as_of_date=None, triggered_by="cron"):
    run_id = f"pto-{uuid.uuid4().hex[:12]}"
    target_date = as_of_date or _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None)).date()
    job_key = f"pto_accrual:{target_date.isoformat()}"
    if not _acquire_job_lock(job_key, run_id, lock_ttl_minutes=15):
        return {"ok": False, "message": "Lock busy; another accrual is running.", "accrued_count": 0}
    accrued_entries = 0
    try:
        settings = _get_staff_settings()
        daily_minutes = _daily_pto_accrual_rate_minutes(settings)
        clinicians = [c for c in _get_clinicians() if c.get("is_accepting_new_clients") or c.get("role")]
        for clinician in clinicians:
            _, eligible_at = _eligible_for_pto(clinician)
            if not eligible_at:
                continue
            first_eligible_date = _utc_naive_to_local_naive(eligible_at).date()
            if target_date < first_eligible_date:
                continue

            conn = db_conn()
            rows = db_execute(
                conn,
                """
                SELECT month_ref FROM PTOLedger
                WHERE clinician_id = ? AND entry_type = 'accrual_daily' AND month_ref IS NOT NULL
                """,
                (clinician["clinician_id"],),
            ).fetchall()
            conn.close()
            existing_dates = {str(row["month_ref"]) for row in rows}

            cursor = first_eligible_date
            while cursor <= target_date:
                day_key = cursor.isoformat()
                if day_key not in existing_dates:
                    _add_pto_ledger_entry(
                        clinician["clinician_id"],
                        "accrual_daily",
                        daily_minutes,
                        f"Daily PTO accrual for {day_key}",
                        created_by=triggered_by,
                        month_ref=day_key,
                        effective_at=datetime(cursor.year, cursor.month, cursor.day, 0, 0).isoformat(),
                    )
                    accrued_entries += 1
                cursor += timedelta(days=1)
        return {
            "ok": True,
            "message": "Daily PTO accrual complete.",
            "accrued_count": accrued_entries,
            "daily_minutes": daily_minutes,
            "as_of_date": target_date.isoformat(),
        }
    finally:
        _release_job_lock(job_key, run_id)


def _run_guardrails_scheduler(month, publish=False, dry_run=True, triggered_by="staff"):
    mode = "publish" if publish else "dry_run"
    run_id = _start_scheduler_run(month, triggered_by, mode)
    job_key = f"monthly_scheduler:{month}"
    if not _acquire_job_lock(job_key, run_id, lock_ttl_minutes=30):
        _finish_scheduler_run(run_id, "skipped_locked", {"reason": "Lock busy"})
        return {"ok": False, "message": "Another scheduler run is already in progress.", "run_id": run_id}
    try:
        if publish and _is_month_published(month):
            summary = {"reason": "Month already published", "month": month}
            _finish_scheduler_run(run_id, "skipped_already_published", summary)
            return {"ok": True, "message": "Schedule already published; no action taken.", "run_id": run_id, "summary": summary}

        settings = _get_staff_settings()
        month_start_local, month_end_local = _month_bounds_local(month)
        month_start_utc = _local_naive_to_utc_naive(month_start_local)
        month_end_utc = _local_naive_to_utc_naive(month_end_local)
        default_location_id = settings.get("default_location_id")
        active_locations = _list_locations(include_inactive=False)
        if not active_locations:
            summary = {"reason": "No active locations configured"}
            _finish_scheduler_run(run_id, "failed", summary)
            return {"ok": False, "message": summary["reason"], "run_id": run_id, "summary": summary}
        if not default_location_id:
            default_location_id = active_locations[0]["id"]
        active_offices_by_location = {
            loc["id"]: [o for o in _list_offices_for_location(loc["id"]) if o["is_active"]]
            for loc in active_locations
        }
        if not any(active_offices_by_location.values()):
            summary = {"reason": "No active offices configured in active locations"}
            _finish_scheduler_run(run_id, "failed", summary)
            return {"ok": False, "message": summary["reason"], "run_id": run_id, "summary": summary}

        clinicians = [c for c in _get_clinicians() if c.get("is_accepting_new_clients")]
        prefs_map = _list_month_preferences(month)
        lookback = int(settings.get("fairness_lookback_months", 3))
        deadline = _preference_deadline_local(month, settings)
        clinician_rows = []
        for clinician in clinicians:
            pref = prefs_map.get(clinician["clinician_id"], _default_preference_for_clinician(clinician["clinician_id"], month))
            is_late = True
            if pref.get("submitted_at"):
                submitted_local = _utc_naive_to_local_naive(_parse_iso(pref["submitted_at"]))
                is_late = submitted_local > deadline
            fairness_points = _rolling_prime_points(clinician["clinician_id"], month, lookback)
            clinician_rows.append({"clinician": clinician, "pref": pref, "is_late": is_late, "fairness_points": fairness_points})
        clinician_rows.sort(key=lambda row: (1 if row["is_late"] else 0, row["fairness_points"], row["clinician"]["name"]))

        weeks = _month_week_starts(month)
        planned = []
        deficits = []
        prime_hours_map = {c["clinician_id"]: 0 for c in clinicians}
        lateness = {row["clinician"]["clinician_id"]: row["is_late"] for row in clinician_rows}
        operating_start = int(settings.get("operating_start_hour", 8))
        room_buffer = int(settings.get("room_buffer_minutes", 10))
        max_fairness = max([row["fairness_points"] for row in clinician_rows], default=0)

        for row in clinician_rows:
            clinician = row["clinician"]
            pref = row["pref"]
            clinician_id = clinician["clinician_id"]
            requested_location_id = (pref.get("in_office_location_id") or pref.get("preferred_location_id") or default_location_id or "").strip()
            if requested_location_id not in active_offices_by_location:
                requested_location_id = default_location_id
            clinician_offices = active_offices_by_location.get(requested_location_id, [])
            pref_slots = (pref.get("in_office_availability_json") or {}).get("slots_by_day") or {}
            has_requested_slots = any(pref_slots.get(str(day)) for day in range(6))
            pto_blocks = _pto_blocks_for_clinician(clinician_id, month_start_utc, month_end_utc)
            weekly_required = float(pref.get("target_hours_per_week") or clinician.get("required_hours_per_week") or 12)
            for week_start in weeks:
                week_end = week_start + timedelta(days=7)
                assigned_hours = 0.0
                days_used = set()
                if not clinician_offices:
                    deficits.append(
                        {
                            "clinician_id": clinician_id,
                            "clinician_name": clinician["name"],
                            "week_start": week_start.date().isoformat(),
                            "required": weekly_required,
                            "assigned": assigned_hours,
                            "deficit": round(weekly_required - assigned_hours, 2),
                            "reason": "No active offices available at requested location.",
                        }
                    )
                    continue
                while assigned_hours < weekly_required:
                    best = None
                    for day_offset in range(6):
                        day_local = week_start + timedelta(days=day_offset)
                        if day_local < month_start_local or day_local >= month_end_local:
                            continue
                        weekday_name = _day_name_from_weekday(day_local.weekday())
                        unavailable = {str(v).lower() for v in pref.get("unavailable_days", [])}
                        if weekday_name in unavailable:
                            continue
                        if pref.get("max_days_per_week") and len(days_used) >= int(pref["max_days_per_week"]) and day_local.date() not in days_used:
                            continue
                        day_open_hours = _day_open_hours_from_settings(day_local, settings)
                        if not day_open_hours:
                            continue
                        for hour in day_open_hours:
                            if hour < operating_start:
                                continue
                            if has_requested_slots:
                                requested_hours = [int(v) for v in (pref_slots.get(str(day_local.weekday())) or [])]
                                if hour not in requested_hours:
                                    continue
                            if pref.get("cannot_work_evenings") and hour >= 17:
                                continue
                            slot_start_local = datetime(day_local.year, day_local.month, day_local.day, hour, 0)
                            slot_end_local = slot_start_local + timedelta(hours=1)
                            slot_start_utc = _local_naive_to_utc_naive(slot_start_local)
                            slot_end_utc = _local_naive_to_utc_naive(slot_end_local)
                            if slot_start_utc < month_start_utc or slot_end_utc > month_end_utc:
                                continue
                            pto_conflict = any(_intervals_overlap(slot_start_utc, slot_end_utc, p_start, p_end) for (p_start, p_end) in pto_blocks)
                            if pto_conflict:
                                continue
                            if _clinician_has_event_conflict(clinician_id, slot_start_utc, slot_end_utc, month_start_utc, month_end_utc, planned):
                                continue

                            office_candidates = clinician_offices[:]
                            if pref.get("preferred_room_type"):
                                office_candidates.sort(key=lambda o: 0 if o.get("room_type") == pref["preferred_room_type"] else 1)
                            chosen_office = None
                            for office in office_candidates:
                                existing_conflicts = _find_office_conflicts(office["id"], slot_start_utc, slot_end_utc)
                                if existing_conflicts:
                                    continue
                                planned_conflict = False
                                for pe in planned:
                                    if pe["office_id"] != office["id"]:
                                        continue
                                    if _buffered_overlap(slot_start_utc, slot_end_utc, pe["start_at_utc"], pe["end_at_utc"], room_buffer):
                                        planned_conflict = True
                                        break
                                if planned_conflict:
                                    continue
                                chosen_office = office
                                break
                            if not chosen_office:
                                continue

                            score = 0
                            score += _preference_day_score(pref.get("preferred_days", []), weekday_name)
                            score += _preference_time_score(pref.get("preferred_time_blocks", []), hour)
                            if pref.get("cluster_days") and day_local.date() in days_used:
                                score += 2
                            if pref.get("preferred_location_id") and pref.get("preferred_location_id") == requested_location_id:
                                score += 2
                            if _is_prime_hour(slot_start_local, settings):
                                score += max(0, (max_fairness - row["fairness_points"])) * 0.5
                            if row["is_late"]:
                                score -= 10
                            candidate = {
                                "clinician_id": clinician_id,
                                "location_id": requested_location_id,
                                "office_id": chosen_office["id"],
                                "start_at_utc": slot_start_utc,
                                "end_at_utc": slot_end_utc,
                                "score": score,
                                "is_prime": _is_prime_hour(slot_start_local, settings),
                            }
                            if best is None or candidate["score"] > best["score"]:
                                best = candidate
                    if not best:
                        break
                    planned.append(best)
                    assigned_hours += 1
                    days_used.add(_utc_naive_to_local_naive(best["start_at_utc"]).date())
                    if best["is_prime"]:
                        prime_hours_map[clinician_id] = prime_hours_map.get(clinician_id, 0) + 1
                if assigned_hours < weekly_required:
                    deficits.append(
                        {
                            "clinician_id": clinician_id,
                            "clinician_name": clinician["name"],
                            "week_start": week_start.date().isoformat(),
                            "required": weekly_required,
                            "assigned": assigned_hours,
                            "deficit": round(weekly_required - assigned_hours, 2),
                            "reason": "No rooms available or hard constraints prevented full assignment.",
                        }
                    )

        by_clinician = {}
        for row in clinicians:
            by_clinician[row["clinician_id"]] = {
                "clinician_id": row["clinician_id"],
                "clinician_name": row["name"],
                "hours_assigned": 0,
                "prime_hours_assigned": prime_hours_map.get(row["clinician_id"], 0),
                "is_late": bool(lateness.get(row["clinician_id"], True)),
            }
        for event in planned:
            by_clinician[event["clinician_id"]]["hours_assigned"] += 1

        summary = {
            "month": month,
            "considered_clinicians": len(clinicians),
            "planned_blocks": len(planned),
            "deficits": deficits,
            "per_clinician": list(by_clinician.values()),
            "late_penalties_applied": [row["clinician"]["clinician_id"] for row in clinician_rows if row["is_late"]],
            "conflict_violations_prevented": 0,
        }

        if publish and not dry_run:
            if _is_month_published(month):
                summary["published"] = False
                summary["reason"] = "Already published"
            else:
                month_start_iso = month_start_utc.isoformat()
                month_end_iso = month_end_utc.isoformat()
                conn = db_conn()
                db_execute(
                    conn,
                    """
                    DELETE FROM ScheduleEvents
                    WHERE event_type = 'in_office_block'
                      AND source = 'auto_generated'
                      AND start_at_utc < ?
                      AND end_at_utc > ?
                    """,
                    (month_end_iso, month_start_iso),
                )
                conn.commit()
                conn.close()
                for event in planned:
                    _create_schedule_event(
                        {
                            "event_type": "in_office_block",
                            "clinician_id": event["clinician_id"],
                            "session_format": "in_person",
                            "location_id": event["location_id"],
                            "office_id": event["office_id"],
                            "start_at_utc": event["start_at_utc"].isoformat(),
                            "end_at_utc": event["end_at_utc"].isoformat(),
                            "title": "Auto-generated in-office block",
                            "notes": f"Scheduler run {run_id}",
                        }
                    )
                conn = db_conn()
                db_execute(
                    conn,
                    """
                    UPDATE ScheduleEvents
                    SET source = 'auto_generated', locked = 1
                    WHERE event_type = 'in_office_block'
                      AND start_at_utc < ?
                      AND end_at_utc > ?
                    """,
                    (month_end_iso, month_start_iso),
                )
                conn.commit()
                conn.close()
                _save_fairness_for_month(month, prime_hours_map, notes=f"Scheduler run {run_id}")
                _touch_schedule_month(
                    month,
                    preferences_locked_at=_get_schedule_month_state(month).get("preferences_locked_at") if _get_schedule_month_state(month) else datetime.now(timezone.utc).isoformat(),
                    published_at=datetime.now(timezone.utc).isoformat(),
                    published_run_id=run_id,
                )
                summary["published"] = True

        _finish_scheduler_run(run_id, "completed", summary)
        return {"ok": True, "run_id": run_id, "summary": summary}
    except Exception as exc:
        _finish_scheduler_run(run_id, "failed", {"error": str(exc)})
        return {"ok": False, "run_id": run_id, "message": str(exc), "summary": {"error": str(exc)}}
    finally:
        _release_job_lock(job_key, run_id)


def _queue_schedule_outbox_drafts(month):
    month_start_local, month_end_local = _month_bounds_local(month)
    month_start_utc = _local_naive_to_utc_naive(month_start_local)
    month_end_utc = _local_naive_to_utc_naive(month_end_local)
    events = _list_schedule_events(start_at=month_start_utc, end_at=month_end_utc)
    clinicians = {c["clinician_id"]: c for c in _get_clinicians(include_inactive=True)}
    by_clinician = {}
    for event in events:
        if event.get("event_type") != "in_office_block":
            continue
        clinician_id = event.get("clinician_id")
        if not clinician_id:
            continue
        by_clinician.setdefault(clinician_id, []).append(event)
    created = 0
    for clinician_id, blocks in by_clinician.items():
        clinician = clinicians.get(clinician_id)
        if not clinician:
            continue
        to_email = (clinician.get("clinician_email") or "").strip() or os.getenv("DEFAULT_CLINICIAN_EMAIL", "").strip()
        if not to_email:
            continue
        lines = []
        for block in sorted(blocks, key=lambda b: b["start_at_utc"])[:40]:
            lines.append(f"- {block['start_at_local']} to {block['end_at_local']} ({block['location_name']}, {block.get('office_name') or 'office TBD'})")
        body = f"Your in-office schedule for {month}\n\n" + "\n".join(lines) + "\n\nPlease check your clinician portal for updates."
        _create_outbox_item(
            {
                "created_by": "system",
                "related_intake_id": None,
                "related_match_record_id": None,
                "email_type": "schedule_published",
                "to_email": to_email,
                "cc_email": None,
                "bcc_email": None,
                "subject": f"Your in-office schedule for {month}",
                "body_text": body,
            }
        )
        created += 1
    return created


def _get_clinician_by_id(clinician_id):
    for clinician in _get_clinicians(include_inactive=True):
        if clinician["clinician_id"] == clinician_id:
            return clinician
    return None


def _list_clinician_events_for_month(clinician_id, month):
    start_local, end_local = _month_bounds_local(month)
    events = _list_schedule_events(
        start_at=_local_naive_to_utc_naive(start_local),
        end_at=_local_naive_to_utc_naive(end_local),
    )
    return [event for event in events if event.get("clinician_id") == clinician_id and event.get("status") == "scheduled"]


def _list_swap_requests_for_month(month, clinician_id=None):
    conn = db_conn()
    if clinician_id:
        rows = db_execute(
            conn,
            """
            SELECT * FROM ScheduleSwapRequests
            WHERE month = ? AND (requester_clinician_id = ? OR target_clinician_id = ?)
            ORDER BY created_at DESC
            """,
            (month, clinician_id, clinician_id),
        ).fetchall()
    else:
        rows = db_execute(
            conn,
            "SELECT * FROM ScheduleSwapRequests WHERE month = ? ORDER BY created_at DESC",
            (month,),
        ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def _create_schedule_swap_request(month, requester_clinician_id, own_event_id, target_event_id, note=""):
    settings = _get_staff_settings()
    now_local = _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None))
    if now_local > _swap_deadline_local(month, settings):
        return False, "Swap deadline has passed for this month."

    month_start_local, month_end_local = _month_bounds_local(month)
    month_start_utc = _local_naive_to_utc_naive(month_start_local)
    month_end_utc = _local_naive_to_utc_naive(month_end_local)
    events = _list_schedule_events(start_at=month_start_utc, end_at=month_end_utc)
    event_map = {event["id"]: event for event in events}

    own_event = event_map.get(own_event_id)
    target_event = event_map.get(target_event_id)
    if not own_event or not target_event:
        return False, "Selected events were not found for this month."
    if own_event.get("event_type") != "in_office_block" or target_event.get("event_type") != "in_office_block":
        return False, "Only in-office blocks can be swapped."
    if own_event.get("clinician_id") != requester_clinician_id:
        return False, "You can only request swaps for your own scheduled block."
    if target_event.get("clinician_id") == requester_clinician_id:
        return False, "Pick another clinician's block for the target."
    if own_event.get("status") != "scheduled" or target_event.get("status") != "scheduled":
        return False, "Only scheduled blocks can be swapped."

    conn = db_conn()
    existing = db_execute(
        conn,
        """
        SELECT request_id FROM ScheduleSwapRequests
        WHERE month = ? AND requester_clinician_id = ? AND own_event_id = ? AND target_event_id = ? AND status = 'requested'
        """,
        (month, requester_clinician_id, own_event_id, target_event_id),
    ).fetchone()
    if existing:
        conn.close()
        return False, "That swap request is already pending."
    now_iso = datetime.now(timezone.utc).isoformat()
    db_execute(
        conn,
        """
        INSERT INTO ScheduleSwapRequests (
            request_id, month, requester_clinician_id, own_event_id, target_event_id, target_clinician_id, note, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'requested', ?)
        """,
        (
            f"swap-{uuid.uuid4().hex[:10]}",
            month,
            requester_clinician_id,
            own_event_id,
            target_event_id,
            target_event.get("clinician_id"),
            note or None,
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    return True, "Swap request submitted."


def _clinician_conflict_in_month(clinician_id, month, start_utc, end_utc, exclude_event_ids=None):
    exclude = set(exclude_event_ids or [])
    events = _list_clinician_events_for_month(clinician_id, month)
    for event in events:
        if event["id"] in exclude:
            continue
        ev_start = _parse_iso(event["start_at_utc"])
        ev_end = _parse_iso(event["end_at_utc"])
        if _intervals_overlap(start_utc, end_utc, ev_start, ev_end):
            return True
    return False


def _accept_schedule_swap_request(request_id, accepting_clinician_id):
    conn = db_conn()
    request_row = db_execute(conn, "SELECT * FROM ScheduleSwapRequests WHERE request_id = ?", (request_id,)).fetchone()
    if not request_row:
        conn.close()
        return False, "Swap request not found."
    request_row = dict(request_row)
    if request_row["status"] != "requested":
        conn.close()
        return False, "Swap request is no longer pending."
    if request_row["target_clinician_id"] != accepting_clinician_id:
        conn.close()
        return False, "Only the targeted clinician can accept this swap."

    settings = _get_staff_settings()
    now_local = _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None))
    if now_local > _swap_deadline_local(request_row["month"], settings):
        conn.close()
        return False, "Swap deadline has passed for this month."

    own_event = db_execute(conn, "SELECT * FROM ScheduleEvents WHERE id = ?", (request_row["own_event_id"],)).fetchone()
    target_event = db_execute(conn, "SELECT * FROM ScheduleEvents WHERE id = ?", (request_row["target_event_id"],)).fetchone()
    if not own_event or not target_event:
        conn.close()
        return False, "Swap event no longer exists."
    own_event = dict(own_event)
    target_event = dict(target_event)

    if own_event.get("status") != "scheduled" or target_event.get("status") != "scheduled":
        conn.close()
        return False, "Swap requires both events to be scheduled."
    if own_event.get("event_type") != "in_office_block" or target_event.get("event_type") != "in_office_block":
        conn.close()
        return False, "Only in-office blocks can be swapped."
    if own_event.get("clinician_id") != request_row["requester_clinician_id"]:
        conn.close()
        return False, "Requester is no longer assigned to the requested block."
    if target_event.get("clinician_id") != request_row["target_clinician_id"]:
        conn.close()
        return False, "Target clinician is no longer assigned to the target block."

    own_start = _parse_iso(own_event["start_at_utc"])
    own_end = _parse_iso(own_event["end_at_utc"])
    target_start = _parse_iso(target_event["start_at_utc"])
    target_end = _parse_iso(target_event["end_at_utc"])
    month = request_row["month"]
    exclude_ids = {own_event["id"], target_event["id"]}

    if _clinician_conflict_in_month(accepting_clinician_id, month, own_start, own_end, exclude_event_ids=exclude_ids):
        conn.close()
        return False, "Swap would create a conflict in your schedule."
    if _clinician_conflict_in_month(request_row["requester_clinician_id"], month, target_start, target_end, exclude_event_ids=exclude_ids):
        conn.close()
        return False, "Swap would create a conflict in requester schedule."

    now_iso = datetime.now(timezone.utc).isoformat()
    db_execute(
        conn,
        "UPDATE ScheduleEvents SET clinician_id = ?, updated_at = ? WHERE id = ?",
        (accepting_clinician_id, now_iso, own_event["id"]),
    )
    db_execute(
        conn,
        "UPDATE ScheduleEvents SET clinician_id = ?, updated_at = ? WHERE id = ?",
        (request_row["requester_clinician_id"], now_iso, target_event["id"]),
    )
    db_execute(
        conn,
        """
        UPDATE ScheduleSwapRequests
        SET status = 'accepted', reviewed_at = ?, accepted_by_clinician_id = ?
        WHERE request_id = ?
        """,
        (now_iso, accepting_clinician_id, request_id),
    )
    db_execute(
        conn,
        """
        UPDATE ScheduleSwapRequests
        SET status = 'cancelled', reviewed_at = ?, accepted_by_clinician_id = ?
        WHERE status = 'requested' AND request_id <> ? AND (
            own_event_id IN (?, ?) OR target_event_id IN (?, ?)
        )
        """,
        (now_iso, accepting_clinician_id, request_id, own_event["id"], target_event["id"], own_event["id"], target_event["id"]),
    )
    conn.commit()
    conn.close()
    return True, "Schedule swap accepted and applied."


def _hour_options_for_ui(settings):
    operating = settings.get("operating_hours_json") or {}
    hours = set()
    for day in range(6):
        for hour in _get_open_hours_for_day(operating.get(str(day), {})):
            hours.add(int(hour))
    values = sorted(hours)
    return [{"value": f"{h:02d}:00", "label": datetime(2000, 1, 1, h, 0).strftime("%I:%M %p").lstrip("0")} for h in values]


def _full_day_hour_options_for_ui():
    return [
        {
            "value": f"{h:02d}:00",
            "label": datetime(2000, 1, 1, h, 0).strftime("%I:%M %p").lstrip("0"),
        }
        for h in range(24)
    ]


def _find_event_by_local_slot(month, clinician_id, local_date_str, local_hour_str, include_other_clinicians=False):
    if not local_date_str or not local_hour_str:
        return None
    try:
        day_local = datetime.strptime(local_date_str, "%Y-%m-%d")
        hour = int(str(local_hour_str).split(":")[0])
    except Exception:
        return None
    slot_start = datetime(day_local.year, day_local.month, day_local.day, hour, 0)
    slot_end = slot_start + timedelta(hours=1)
    month_start_local, month_end_local = _month_bounds_local(month)
    events = _list_schedule_events(
        start_at=_local_naive_to_utc_naive(month_start_local),
        end_at=_local_naive_to_utc_naive(month_end_local),
    )
    matches = []
    for event in events:
        if event.get("status") != "scheduled" or event.get("event_type") != "in_office_block":
            continue
        if include_other_clinicians:
            if event.get("clinician_id") == clinician_id:
                continue
        else:
            if event.get("clinician_id") != clinician_id:
                continue
        ev_start = _utc_naive_to_local_naive(_parse_iso(event["start_at_utc"]))
        ev_end = _utc_naive_to_local_naive(_parse_iso(event["end_at_utc"]))
        if _intervals_overlap(slot_start, slot_end, ev_start, ev_end):
            matches.append(event)
    if not matches:
        return None
    matches.sort(key=lambda e: (e.get("clinician_name") or "", e.get("office_name") or ""))
    return matches[0]


def _create_pto_request(clinician_id, start_at_utc, end_at_utc, reason):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO PTORequests (request_id, clinician_id, start_at_utc, end_at_utc, reason, status, created_at)
        VALUES (?, ?, ?, ?, ?, 'requested', ?)
        """,
        (f"ptor-{uuid.uuid4().hex[:10]}", clinician_id, start_at_utc, end_at_utc, reason, now_iso),
    )
    conn.commit()
    conn.close()


def _list_pto_requests(clinician_id=None):
    conn = db_conn()
    if clinician_id:
        rows = db_execute(conn, "SELECT * FROM PTORequests WHERE clinician_id = ? ORDER BY created_at DESC", (clinician_id,)).fetchall()
    else:
        rows = db_execute(conn, "SELECT * FROM PTORequests ORDER BY created_at DESC", ()).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def _clinician_client_counts():
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT final_assignment_clinician_id AS clinician_id, COUNT(*) AS client_count
        FROM MatchRecords
        WHERE final_assignment_clinician_id IS NOT NULL AND assignment_status = 'assigned'
        GROUP BY final_assignment_clinician_id
        """,
    ).fetchall()
    conn.close()
    counts = {}
    for row in rows:
        counts[row["clinician_id"]] = int(row["client_count"] or 0)
    return counts


def _review_pto_request(request_id, status, reviewed_by="staff", note="", create_block=True):
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM PTORequests WHERE request_id = ?", (request_id,)).fetchone()
    if not row:
        conn.close()
        return False, "PTO request not found."
    request_row = dict(row)
    if request_row["status"] != "requested":
        conn.close()
        return False, "PTO request already reviewed."
    if status == "approved" and create_block:
        locations = _list_locations(include_inactive=False)
        default_location = _get_staff_settings().get("default_location_id") or (locations[0]["id"] if locations else None)
        if not default_location:
            conn.close()
            return False, "Cannot approve PTO without an active default location."
    reviewed_at = datetime.now(timezone.utc).isoformat()
    db_execute(
        conn,
        """
        UPDATE PTORequests
        SET status = ?, reviewed_by = ?, reviewed_at = ?, review_note = ?
        WHERE request_id = ?
        """,
        (status, reviewed_by, reviewed_at, note or None, request_id),
    )
    conn.commit()
    conn.close()

    if status == "approved" and create_block:
        start_utc = _parse_iso(request_row["start_at_utc"])
        end_utc = _parse_iso(request_row["end_at_utc"])
        duration_minutes = int((end_utc - start_utc).total_seconds() // 60)
        _add_pto_ledger_entry(
            request_row["clinician_id"],
            "usage",
            -abs(duration_minutes),
            f"PTO usage from request {request_id}",
            created_by=reviewed_by,
        )
        _create_schedule_event(
            {
                "event_type": "PTO",
                "clinician_id": request_row["clinician_id"],
                "session_format": None,
                "location_id": default_location,
                "office_id": None,
                "start_at_utc": request_row["start_at_utc"],
                "end_at_utc": request_row["end_at_utc"],
                "title": "Approved PTO",
                "notes": note or None,
            }
        )
        conn = db_conn()
        db_execute(
            conn,
            """
            UPDATE ScheduleEvents
            SET source = 'clinician_request', locked = 1
            WHERE clinician_id = ? AND event_type = 'PTO' AND start_at_utc = ? AND end_at_utc = ?
            """,
            (request_row["clinician_id"], request_row["start_at_utc"], request_row["end_at_utc"]),
        )
        conn.commit()
        conn.close()
    return True, f"PTO request {status}."


def _update_staff_scheduling_settings(payload):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE StaffSettings
        SET room_buffer_minutes = ?, prime_start_hour = ?, prime_end_hour = ?,
            operating_start_hour = ?, operating_end_hour = ?, monthly_preference_deadline_day = ?,
            monthly_preference_deadline_hour = ?, monthly_preference_deadline_minute = ?,
            swap_deadline_day = ?, swap_deadline_hour = ?, swap_deadline_minute = ?,
            operating_hours_json = ?, fairness_lookback_months = ?, pto_day_minutes = ?,
            pto_days_per_year = ?, pto_waiting_period_days = ?, default_location_id = ?, updated_at = ?
        """,
        (
            int(payload.get("room_buffer_minutes", 10)),
            int(payload.get("prime_start_hour", 16)),
            int(payload.get("prime_end_hour", 19)),
            int(payload.get("operating_start_hour", 8)),
            int(payload.get("operating_end_hour", 20)),
            int(payload.get("monthly_preference_deadline_day", 20)),
            int(payload.get("monthly_preference_deadline_hour", 17)),
            int(payload.get("monthly_preference_deadline_minute", 0)),
            int(payload.get("swap_deadline_day", 25)),
            int(payload.get("swap_deadline_hour", 17)),
            int(payload.get("swap_deadline_minute", 0)),
            _as_json(payload.get("operating_hours_json") or _default_operating_hours()),
            int(payload.get("fairness_lookback_months", 3)),
            int(payload.get("pto_day_minutes", 480)),
            float(payload.get("pto_days_per_year", 10)),
            int(payload.get("pto_waiting_period_days", 90)),
            payload.get("default_location_id"),
            now_iso,
        ),
    )
    conn.commit()
    conn.close()


def _seasonal_weight_for_month(target_month_num, observed_month_num):
    diff = abs(int(target_month_num) - int(observed_month_num))
    diff = min(diff, 12 - diff)
    if diff == 0:
        return 1.8
    if diff == 1:
        return 1.25
    if diff == 2:
        return 1.1
    return 1.0


def _active_office_capacity(location_id=None):
    if location_id:
        offices = [o for o in _list_offices_for_location(location_id) if o.get("is_active")]
        return max(1, len(offices))
    locations = _list_locations(include_inactive=False)
    total = 0
    for location in locations:
        offices = [o for o in _list_offices_for_location(location["id"]) if o.get("is_active")]
        total += len(offices)
    return max(1, total)


def _update_prime_hours_values(prime_start_hour, prime_end_hour, target_month, triggered_by, summary):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE StaffSettings
        SET prime_start_hour = ?, prime_end_hour = ?, prime_hours_last_calculated_at = ?,
            prime_hours_last_calculated_month = ?, prime_hours_last_calculated_by = ?,
            prime_hours_calc_summary_json = ?, updated_at = ?
        """,
        (
            int(prime_start_hour),
            int(prime_end_hour),
            now_iso,
            target_month,
            triggered_by,
            _as_json(summary),
            now_iso,
        ),
    )
    conn.commit()
    conn.close()


def _calculate_prime_hours_from_history(target_month, location_id=None):
    settings = _get_staff_settings()
    target_month_num = int(str(target_month).split("-")[1])
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    lookback_start_utc = now_utc - timedelta(days=365 * 2)

    capacity_units = _active_office_capacity(location_id=location_id)
    numerator = {hour: 0.0 for hour in range(24)}
    denominator = {hour: 0.0 for hour in range(24)}

    cursor_local = _utc_naive_to_local_naive(lookback_start_utc).replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = _utc_naive_to_local_naive(now_utc).replace(hour=0, minute=0, second=0, microsecond=0)
    while cursor_local <= end_local:
        weekday = cursor_local.weekday()
        if weekday <= 5:
            month_weight = _seasonal_weight_for_month(target_month_num, cursor_local.month)
            day_open_hours = _get_open_hours_for_day((settings.get("operating_hours_json") or {}).get(str(weekday), {}))
            for hour in day_open_hours:
                denominator[hour] += month_weight * capacity_units
        cursor_local += timedelta(days=1)

    events = _list_schedule_events(start_at=lookback_start_utc, end_at=now_utc)
    for event in events:
        if event.get("status") != "scheduled":
            continue
        if event.get("event_type") != "session":
            continue
        if location_id and event.get("location_id") != location_id:
            continue
        start_local = _utc_naive_to_local_naive(_parse_iso(event["start_at_utc"]))
        end_local_event = _utc_naive_to_local_naive(_parse_iso(event["end_at_utc"]))
        if end_local_event <= start_local:
            continue

        month_weight = _seasonal_weight_for_month(target_month_num, start_local.month)
        bucket = start_local.replace(minute=0, second=0, microsecond=0)
        while bucket < end_local_event:
            bucket_end = bucket + timedelta(hours=1)
            if _intervals_overlap(start_local, end_local_event, bucket, bucket_end):
                numerator[bucket.hour] += month_weight
            bucket = bucket_end

    utilization = {}
    for hour in range(24):
        denom = denominator[hour]
        utilization[hour] = (numerator[hour] / denom) if denom > 0 else 0.0

    current_span = int(settings.get("prime_end_hour", 19)) - int(settings.get("prime_start_hour", 16))
    span = max(2, min(6, current_span if current_span > 0 else 3))

    best_score = -1.0
    best_start = int(settings.get("prime_start_hour", 16))
    for start_hour in range(0, 24 - span + 1):
        window_hours = list(range(start_hour, start_hour + span))
        if sum(denominator[h] for h in window_hours) <= 0:
            continue
        score = sum(utilization[h] for h in window_hours) / float(span)
        if score > best_score:
            best_score = score
            best_start = start_hour

    best_end = min(24, best_start + span)
    top_hours = sorted(
        [
            {
                "hour": hour,
                "hour_label": datetime(2000, 1, 1, hour, 0).strftime("%I:%M %p").lstrip("0"),
                "utilization": round(utilization[hour], 4),
                "booked_weighted": round(numerator[hour], 2),
            }
            for hour in range(24)
        ],
        key=lambda row: row["utilization"],
        reverse=True,
    )[:5]

    return {
        "target_month": target_month,
        "location_id": location_id,
        "suggested_start_hour": best_start,
        "suggested_end_hour": best_end,
        "window_span_hours": span,
        "best_score": round(best_score, 4) if best_score >= 0 else 0.0,
        "history_window_days": 365 * 2,
        "seasonality_weighting": "same-month=1.8, adjacent=1.25, two-month-away=1.1, other=1.0",
        "top_hour_utilization": top_hours,
    }


def _calculate_and_store_prime_hours(target_month, triggered_by="staff", location_id=None):
    summary = _calculate_prime_hours_from_history(target_month=target_month, location_id=location_id)
    _update_prime_hours_values(
        summary["suggested_start_hour"],
        summary["suggested_end_hour"],
        target_month=target_month,
        triggered_by=triggered_by,
        summary=summary,
    )
    return summary


def _verify_cron_secret():
    expected = os.getenv("CRON_SECRET", "").strip()
    if not expected:
        return False
    auth = request.headers.get("authorization", "")
    provided = ""
    if auth.lower().startswith("bearer "):
        provided = auth.split(" ", 1)[1].strip()
    if not provided:
        provided = (request.args.get("secret") or request.headers.get("x-cron-secret") or "").strip()
    return provided == expected


def _make_mailto_url(to_email, subject, body_text, cc=None, bcc=None):
    from urllib.parse import quote

    query = [f"subject={quote(subject or '')}", f"body={quote(body_text or '')}"]
    if cc:
        query.append(f"cc={quote(cc)}")
    if bcc:
        query.append(f"bcc={quote(bcc)}")
    # Allow comma-delimited recipient lists for "send to all" flows.
    return f"mailto:{quote(to_email, safe='@,')}" + f"?{'&'.join(query)}"


def _list_outbox_items():
    conn = db_conn()
    rows = db_execute(
        conn,
        "SELECT * FROM EmailOutbox WHERE status IN ('draft','opened','failed') ORDER BY created_at DESC LIMIT 200",
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _list_outbox_sent_items():
    conn = db_conn()
    rows = db_execute(
        conn,
        "SELECT * FROM EmailOutbox WHERE status = 'marked_sent' ORDER BY marked_sent_at DESC, created_at DESC LIMIT 200",
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _get_outbox_item(item_id):
    conn = db_conn()
    row = db_execute(conn, "SELECT * FROM EmailOutbox WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _update_outbox_item(item_id, payload):
    conn = db_conn()
    db_execute(
        conn,
        """
        UPDATE EmailOutbox
        SET related_intake_id = ?, related_match_record_id = ?, email_type = ?, to_email = ?,
            cc_email = ?, bcc_email = ?, subject = ?, body_text = ?
        WHERE id = ?
        """,
        (
            payload.get("related_intake_id"),
            payload.get("related_match_record_id"),
            payload.get("email_type", "other"),
            payload["to_email"],
            payload.get("cc_email"),
            payload.get("bcc_email"),
            payload["subject"],
            payload["body_text"],
            item_id,
        ),
    )
    conn.commit()
    conn.close()


def _sent_email_types_for_intake(related_intake_id):
    if not related_intake_id:
        return set()
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT DISTINCT email_type FROM EmailOutbox
        WHERE related_intake_id = ? AND status = 'marked_sent'
        """,
        (related_intake_id,),
    ).fetchall()
    conn.close()
    return {row["email_type"] for row in rows}


def _sent_email_matrix():
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT related_intake_id, email_type
        FROM EmailOutbox
        WHERE status = 'marked_sent' AND related_intake_id IS NOT NULL
        """,
    ).fetchall()
    conn.close()
    matrix = set()
    for row in rows:
        matrix.add((row["related_intake_id"], row["email_type"]))
    return matrix


def _sent_board_email_matrix():
    conn = db_conn()
    rows = db_execute(
        conn,
        """
        SELECT related_match_record_id, email_type
        FROM EmailOutbox
        WHERE status = 'marked_sent' AND related_match_record_id LIKE 'board:%'
        """,
    ).fetchall()
    conn.close()
    matrix = set()
    board_people = _list_room_schedulers()
    board_refs = [f"board:{person['scheduler_id']}" for person in board_people]
    for row in rows:
        ref = row["related_match_record_id"]
        email_type = row["email_type"]
        if str(ref).startswith("board_all:"):
            all_type = str(ref).split(":", 1)[1]
            if all_type == email_type:
                for board_ref in board_refs:
                    matrix.add((board_ref, email_type))
            continue
        matrix.add((ref, email_type))
    return matrix


def _default_email_templates():
    return {
        "screener_invite": {
            "subject": "Next Steps: Intake Screener",
            "body": "Hello,\\n\\nPlease complete your intake screener using the secure link provided by our office.\\n\\nThank you.",
        },
        "assignment_next_steps": {
            "subject": "Your Therapy Assignment and Next Steps",
            "body": "Hello,\\n\\nYour intake has been reviewed. Please follow scheduling instructions sent by our office.\\n\\nThank you.",
        },
        "triage_internal": {
            "subject": "Triage Needed",
            "body": "Internal notice:\\n\\nA case has been routed to triage. Please review the internal dashboard for details.",
        },
        "reminder": {
            "subject": "Appointment Reminder",
            "body": "Hello,\\n\\nThis is a reminder about your upcoming appointment.\\n\\nThank you.",
        },
        "schedule_published": {
            "subject": "Your in-office schedule",
            "body": "Hello,\\n\\nYour in-office schedule is ready in the clinician portal.\\n\\nThank you.",
        },
        "pto_decision": {
            "subject": "PTO request update",
            "body": "Hello,\\n\\nYour PTO request status has been updated.\\n\\nThank you.",
        },
        "board_update": {
            "subject": "Board Update",
            "body": "Hello,\\n\\nHere is this week's board update.\\n\\nThank you.",
        },
        "board_meeting": {
            "subject": "Board Meeting",
            "body": "Hello,\\n\\nThis is your board meeting notice.\\n\\nThank you.",
        },
        "board_vote": {
            "subject": "Board Vote",
            "body": "Hello,\\n\\nPlease review and submit your vote.\\n\\nThank you.",
        },
        "other": {"subject": "", "body": ""},
    }


def _email_templates():
    templates = _default_email_templates()
    raw = _get_config("email_templates")
    if not raw:
        return templates
    try:
        stored = json.loads(raw)
    except Exception:
        return templates
    if not isinstance(stored, dict):
        return templates
    for key, value in stored.items():
        if not isinstance(value, dict):
            continue
        templates[key] = {
            "subject": str(value.get("subject", templates.get(key, {}).get("subject", ""))),
            "body": str(value.get("body", templates.get(key, {}).get("body", ""))),
        }
    return templates


def _save_email_template(template_key, subject, body):
    templates = _email_templates()
    templates[template_key] = {"subject": subject, "body": body}
    _set_config("email_templates", json.dumps(templates, ensure_ascii=True))


def _create_outbox_item(payload):
    now_iso = datetime.now(timezone.utc).isoformat()
    item_id = f"outbox-{uuid.uuid4().hex[:10]}"
    conn = db_conn()
    db_execute(
        conn,
        """
        INSERT INTO EmailOutbox (
            id, created_at, created_by, related_intake_id, related_match_record_id, email_type,
            to_email, cc_email, bcc_email, subject, body_text, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')
        """,
        (
            item_id,
            now_iso,
            payload.get("created_by"),
            payload.get("related_intake_id"),
            payload.get("related_match_record_id"),
            payload.get("email_type", "other"),
            payload["to_email"],
            payload.get("cc_email"),
            payload.get("bcc_email"),
            payload["subject"],
            payload["body_text"],
        ),
    )
    conn.commit()
    conn.close()


def _update_outbox_status(ids, status):
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = db_conn()
    for item_id in ids:
        opened_at = now_iso if status == "opened" else None
        marked_sent_at = now_iso if status == "marked_sent" else None
        db_execute(
            conn,
            """
            UPDATE EmailOutbox
            SET status = ?, opened_at = COALESCE(?, opened_at), marked_sent_at = COALESCE(?, marked_sent_at)
            WHERE id = ?
            """,
            (status, opened_at, marked_sent_at, item_id),
        )
    conn.commit()
    conn.close()


def _delete_outbox_items(ids):
    conn = db_conn()
    for item_id in ids:
        db_execute(
            conn,
            "DELETE FROM EmailOutbox WHERE id = ? AND status IN ('draft','opened','failed')",
            (item_id,),
        )
    conn.commit()
    conn.close()


@app.route("/")
def index():
    logo_path = os.path.join(BASE_DIR, "public", "garden-refuge-logo.png")
    has_logo = os.path.exists(logo_path)
    return render_template("index.html", has_logo=has_logo)


@app.route("/public/<path:filename>")
def public_files(filename):
    return send_from_directory(os.path.join(BASE_DIR, "public"), filename)


@app.route("/staff/login", methods=["GET", "POST"])
def staff_login():
    if request.method == "POST":
        submitted = request.form.get("staff_access_code", "")
        if _verify_staff_password(submitted):
            session["is_staff"] = True
            session["is_admin"] = False
            session["is_board"] = False
            session.pop("clinician_id", None)
            flash("Staff login successful.", "success")
            next_path = request.args.get("next") or url_for("matches_list")
            return redirect(next_path)
        flash("Invalid staff password.", "error")
    return render_template("staff_login.html")


@app.route("/staff")
def staff_entry():
    return redirect(url_for("staff_login"))


@app.route("/board/login", methods=["GET", "POST"])
def board_login():
    if request.method == "POST":
        submitted = request.form.get("board_password", "")
        if _verify_board_password(submitted):
            session["is_board"] = True
            session["is_staff"] = False
            session["is_admin"] = False
            session.pop("clinician_id", None)
            flash("Board login successful.", "success")
            next_path = request.form.get("next") or request.args.get("next") or url_for("staff_rooms_scheduler")
            return redirect(next_path)
        flash("Invalid board password.", "error")
    return render_template("board_login.html")


@app.route("/board")
def board_entry():
    if _is_board_authenticated():
        return redirect(url_for("staff_rooms_scheduler"))
    return redirect(url_for("board_login"))


@app.route("/administration/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        submitted = request.form.get("admin_password", "")
        if _verify_admin_password(submitted):
            session["is_admin"] = True
            session["is_staff"] = False
            session["is_board"] = False
            session.pop("clinician_id", None)
            flash("Administration login successful.", "success")
            next_path = request.form.get("next") or request.args.get("next") or url_for("settings_home")
            return redirect(next_path)
        flash("Invalid administration password.", "error")
    return render_template("admin_unlock.html")


@app.route("/administration")
def administration_entry():
    if _is_admin_authenticated():
        return redirect(url_for("settings_home"))
    return redirect(url_for("admin_login"))


@app.route("/staff/logout", methods=["POST"])
def staff_logout():
    session["is_staff"] = False
    session["is_admin"] = False
    session["is_board"] = False
    session.pop("clinician_id", None)
    flash("Logged out.", "success")
    return redirect(url_for("index"))


@app.route("/administration/unlock", methods=["GET", "POST"])
def admin_unlock():
    return redirect(url_for("admin_login", next=request.args.get("next")))


@app.route("/staff/change-password", methods=["GET", "POST"])
@_require_admin_access
def staff_change_password():
    clinicians = _get_clinicians(include_inactive=True)
    if request.method == "POST":
        account_type = request.form.get("account_type", "").strip()
        clinician_id = request.form.get("clinician_id", "").strip()
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 8:
            flash("New password must be at least 8 characters.", "error")
            return redirect(url_for("staff_change_password"))

        if new_password != confirm_password:
            flash("New password and confirmation do not match.", "error")
            return redirect(url_for("staff_change_password"))

        if account_type == "staff":
            _update_staff_password(new_password)
            flash("Staff password updated.", "success")
            return redirect(url_for("staff_change_password"))
        if account_type == "admin":
            _update_admin_password(new_password)
            flash("Administration password updated.", "success")
            return redirect(url_for("staff_change_password"))
        if account_type == "board":
            _update_board_password(new_password)
            flash("Board password updated.", "success")
            return redirect(url_for("staff_change_password"))
        if account_type == "clinician":
            if not clinician_id:
                flash("Choose a clinician first.", "error")
                return redirect(url_for("staff_change_password"))
            clinician = _get_clinician_by_id(clinician_id)
            if not clinician:
                flash("Clinician not found.", "error")
                return redirect(url_for("staff_change_password"))
            _update_clinician_password(clinician_id, new_password)
            flash(f"Clinician password updated for {clinician.get('name') or clinician_id}.", "success")
            return redirect(url_for("staff_change_password"))
        flash("Choose which account password to update.", "error")
        return redirect(url_for("staff_change_password"))

    return render_template("staff_change_password.html", clinicians=clinicians)


@app.route("/settings")
@_require_admin_access
def settings_home():
    return render_template(
        "settings.html",
        clinician_id_year_suffix=f"{datetime.now(LOCAL_TZ).year % 100:02d}",
    )


@app.route("/staff/room-schedulers", methods=["GET", "POST"])
@_require_admin_access
def staff_room_schedulers():
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        if action == "create":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip()
            if not name:
                flash("Name is required.", "error")
            else:
                _create_room_scheduler(name, email=email)
                flash("Board member added.", "success")
            return redirect(url_for("staff_room_schedulers"))
        if action == "toggle":
            scheduler_id = request.form.get("scheduler_id", "").strip()
            is_active = request.form.get("is_active") == "1"
            if scheduler_id:
                _toggle_room_scheduler_active(scheduler_id, is_active)
                flash("Board member status updated.", "success")
            return redirect(url_for("staff_room_schedulers"))

    return render_template(
        "staff_room_schedulers.html",
        schedulers=_list_room_schedulers(include_inactive=True),
    )


@app.route("/clinician/login", methods=["GET", "POST"])
def clinician_login():
    if request.method == "POST":
        clinician_id = request.form.get("clinician_id", "").strip()
        clinician_password = request.form.get("clinician_password", "")
        clinician = _get_clinician_by_id(clinician_id)
        if not clinician:
            flash("Clinician not found.", "error")
            return redirect(url_for("clinician_login"))
        if not _verify_clinician_password(clinician_id, clinician_password):
            flash("Invalid clinician password.", "error")
            return redirect(url_for("clinician_login"))
        session["clinician_id"] = clinician_id
        flash("Clinician login successful.", "success")
        return redirect(url_for("clinician_schedule"))
    clinicians = [c for c in _get_clinicians() if c.get("is_accepting_new_clients")]
    return render_template("clinician_login.html", clinicians=clinicians)


@app.route("/clinician/logout", methods=["POST"])
def clinician_logout():
    session.pop("clinician_id", None)
    flash("Clinician logged out.", "success")
    return redirect(url_for("index"))


@app.route("/clinician/preferences", methods=["GET", "POST"])
@_require_clinician_auth
def clinician_preferences():
    clinician_id = session.get("clinician_id")
    clinician = _get_clinician_by_id(clinician_id)
    month = request.args.get("month", "").strip() or _month_from_now(1)
    settings = _get_staff_settings()
    deadline_local = _preference_deadline_local(month, settings)
    locked = _is_preferences_locked(month)
    current_pref = _list_month_preferences(month).get(clinician_id, _default_preference_for_clinician(clinician_id, month))
    if request.method == "POST":
        month = request.form.get("month", "").strip() or month
        if _is_preferences_locked(month):
            flash("Preferences are locked for this month.", "error")
            return redirect(url_for("clinician_preferences", month=month))
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        now_local = _utc_naive_to_local_naive(now_utc)
        payload = {
            "pref_id": current_pref.get("pref_id") or f"pref-{uuid.uuid4().hex[:10]}",
            "clinician_id": clinician_id,
            "month": month,
            "submitted_at": now_utc.isoformat(),
            "is_late": now_local > _preference_deadline_local(month, settings),
            "unavailable_days": _parse_multi("unavailable_days"),
            "cannot_work_evenings": _parse_bool("cannot_work_evenings"),
            "max_days_per_week": int(request.form.get("max_days_per_week") or 0) or None,
            "max_consecutive_hours": int(request.form.get("max_consecutive_hours") or 0) or None,
            "preferred_days": _parse_multi("preferred_days"),
            "preferred_time_blocks": _parse_multi("preferred_time_blocks"),
            "preferred_location_id": request.form.get("preferred_location_id", "").strip() or None,
            "preferred_room_type": request.form.get("preferred_room_type", "").strip() or None,
            "in_office_location_id": request.form.get("in_office_location_id", "").strip() or None,
            "in_office_availability_json": _parse_in_office_slots("in_office_slots"),
            "cluster_days": _parse_bool("cluster_days"),
            "target_hours_per_week": float(request.form.get("target_hours_per_week") or 0) or None,
            "notes": request.form.get("notes", "").strip() or None,
        }
        _upsert_month_preference(payload)
        flash("Preferences submitted.", "success")
        return redirect(url_for("clinician_preferences", month=month))
    return render_template(
        "clinician_preferences.html",
        clinician=clinician,
        month=month,
        settings=settings,
        deadline_local=deadline_local,
        locked=locked,
        pref=current_pref,
        locations=_list_locations(include_inactive=False),
        in_office_grid=_monthly_in_office_slot_grid(settings),
        in_office_calendar=_monthly_in_office_calendar(settings),
        slot_selected=_slot_selected,
    )


@app.route("/clinician/pto", methods=["GET", "POST"])
@_require_clinician_auth
def clinician_pto():
    clinician_id = session.get("clinician_id")
    clinician = _get_clinician_by_id(clinician_id)
    eligible, eligible_at = _eligible_for_pto(clinician)
    if request.method == "POST":
        start_input = request.form.get("start_at_local", "").strip()
        end_input = request.form.get("end_at_local", "").strip()
        if not start_input or not end_input:
            flash("Start and end times are required.", "error")
            return redirect(url_for("clinician_pto"))
        start_utc = _local_naive_to_utc_naive(datetime.fromisoformat(start_input))
        end_utc = _local_naive_to_utc_naive(datetime.fromisoformat(end_input))
        if end_utc <= start_utc:
            flash("End time must be after start time.", "error")
            return redirect(url_for("clinician_pto"))
        if not eligible:
            flash("PTO is not yet available for your profile.", "error")
            return redirect(url_for("clinician_pto"))
        requested_minutes = int((end_utc - start_utc).total_seconds() // 60)
        balance = _pto_balance_minutes(clinician_id)
        if requested_minutes > balance:
            flash("Requested PTO exceeds available balance.", "error")
            return redirect(url_for("clinician_pto"))
        _create_pto_request(clinician_id, start_utc.isoformat(), end_utc.isoformat(), request.form.get("reason", "").strip() or None)
        flash("PTO request submitted.", "success")
        return redirect(url_for("clinician_pto"))
    return render_template(
        "clinician_pto.html",
        clinician=clinician,
        balance_minutes=_pto_balance_minutes(clinician_id),
        eligible=eligible,
        eligible_at=eligible_at,
        requests=_list_pto_requests(clinician_id=clinician_id),
    )


@app.route("/clinician/schedule", methods=["GET", "POST"])
@_require_clinician_auth
def clinician_schedule():
    clinician_id = session.get("clinician_id")
    clinician = _get_clinician_by_id(clinician_id)
    month = request.args.get("month", "").strip() or _month_from_now(0)
    if request.method == "POST":
        month = request.form.get("month", "").strip() or month
        action = request.form.get("action", "").strip()
        if action == "request_swap":
            current_day = request.form.get("current_day", "").strip()
            current_hour = request.form.get("current_hour", "").strip()
            request_day = request.form.get("request_day", "").strip()
            request_hour = request.form.get("request_hour", "").strip()
            own_event = _find_event_by_local_slot(month, clinician_id, current_day, current_hour, include_other_clinicians=False)
            target_event = _find_event_by_local_slot(month, clinician_id, request_day, request_hour, include_other_clinicians=True)
            if not own_event:
                flash("No current in-office block found for the selected current day/hour.", "error")
                return redirect(url_for("clinician_schedule", month=month))
            if not target_event:
                flash("No other clinician in-office block found for the requested day/hour.", "error")
                return redirect(url_for("clinician_schedule", month=month))
            note = request.form.get("swap_note", "").strip()
            ok, msg = _create_schedule_swap_request(month, clinician_id, own_event["id"], target_event["id"], note=note)
            flash(msg, "success" if ok else "error")
            return redirect(url_for("clinician_schedule", month=month))
        if action == "accept_swap":
            request_id = request.form.get("request_id", "").strip()
            ok, msg = _accept_schedule_swap_request(request_id, clinician_id)
            flash(msg, "success" if ok else "error")
            return redirect(url_for("clinician_schedule", month=month))
    events = _list_clinician_events_for_month(clinician_id, month)
    month_start_local, month_end_local = _month_bounds_local(month)
    month_events = _list_schedule_events(
        start_at=_local_naive_to_utc_naive(month_start_local),
        end_at=_local_naive_to_utc_naive(month_end_local),
    )
    event_map = {e["id"]: e for e in month_events}
    own_blocks = [e for e in month_events if e.get("status") == "scheduled" and e.get("event_type") == "in_office_block" and e.get("clinician_id") == clinician_id]
    target_blocks = [e for e in month_events if e.get("status") == "scheduled" and e.get("event_type") == "in_office_block" and e.get("clinician_id") != clinician_id]
    swaps = _list_swap_requests_for_month(month, clinician_id=clinician_id)
    incoming_swaps = []
    for req in swaps:
        if req.get("status") != "requested" or req.get("target_clinician_id") != clinician_id:
            continue
        own_event = event_map.get(req.get("own_event_id"))
        target_event = event_map.get(req.get("target_event_id"))
        own_start = _utc_naive_to_local_naive(_parse_iso(own_event["start_at_utc"])) if own_event else None
        target_start = _utc_naive_to_local_naive(_parse_iso(target_event["start_at_utc"])) if target_event else None
        incoming_swaps.append(
            {
                **req,
                "current_day_display": own_start.strftime("%m/%d/%y") if own_start else "-",
                "current_hour_display": own_start.strftime("%I:%M %p").lstrip("0") if own_start else "-",
                "request_day_display": target_start.strftime("%m/%d/%y") if target_start else "-",
                "request_hour_display": target_start.strftime("%I:%M %p").lstrip("0") if target_start else "-",
            }
        )
    clinicians = {c["clinician_id"]: c for c in _get_clinicians(include_inactive=True)}
    settings = _get_staff_settings()
    swap_deadline = _swap_deadline_local(month, settings)
    now_local = _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None))
    return render_template(
        "clinician_schedule.html",
        clinician=clinician,
        month=month,
        events=events,
        own_blocks=own_blocks,
        target_blocks=target_blocks,
        swaps=swaps,
        incoming_swaps=incoming_swaps,
        clinician_map=clinicians,
        swap_deadline_local=swap_deadline,
        swap_window_open=now_local <= swap_deadline,
        hour_options=_hour_options_for_ui(settings),
    )


@app.route("/staff/settings/scheduling", methods=["GET", "POST"])
@_require_admin_access
def staff_settings_scheduling():
    selected_month = request.args.get("month", "").strip() or _month_from_now(1)
    settings = _get_staff_settings()
    locations = _list_locations(include_inactive=False)
    location_map = {loc["id"]: loc for loc in _list_locations(include_inactive=True)}
    if request.method == "POST":
        action = request.form.get("action", "save_guardrails").strip() or "save_guardrails"
        selected_month = request.form.get("selected_month", "").strip() or selected_month
        if action == "calculate_prime_hours":
            target_month = request.form.get("target_month", "").strip() or selected_month or _month_from_now(1)
            target_location_id = settings.get("default_location_id") or None
            summary = _calculate_and_store_prime_hours(
                target_month=target_month,
                triggered_by="staff",
                location_id=target_location_id,
            )
            start_label = datetime(2000, 1, 1, summary["suggested_start_hour"], 0).strftime("%I:%M %p").lstrip("0")
            end_label = datetime(2000, 1, 1, summary["suggested_end_hour"] % 24, 0).strftime("%I:%M %p").lstrip("0")
            flash(
                f"Calculated prime hours for {target_month}: {start_label} - {end_label} (based on last 2 years, seasonal weighted).",
                "success",
            )
            return redirect(url_for("staff_settings_scheduling", month=selected_month))
        pref_deadline_hour, pref_deadline_minute = _parse_deadline_time(
            request.form.get("monthly_preference_deadline_time", "17:00"),
            default_hour=17,
            default_minute=0,
        )
        swap_deadline_hour, swap_deadline_minute = _parse_deadline_time(
            request.form.get("swap_deadline_time", "17:00"),
            default_hour=17,
            default_minute=0,
        )
        fallback_open_hour, _ = _parse_deadline_time(
            request.form.get("operating_start_hour", "08:00"),
            default_hour=8,
            default_minute=0,
        )
        fallback_close_hour, _ = _parse_deadline_time(
            request.form.get("operating_end_hour", "20:00"),
            default_hour=20,
            default_minute=0,
        )
        prime_start_hour, _ = _parse_deadline_time(
            request.form.get("prime_start_hour", "16:00"),
            default_hour=16,
            default_minute=0,
        )
        prime_end_hour, _ = _parse_deadline_time(
            request.form.get("prime_end_hour", "19:00"),
            default_hour=19,
            default_minute=0,
        )
        operating_hours_json = _default_operating_hours()
        for day_idx in range(6):
            is_open = request.form.get(f"operating_day_{day_idx}") == "on"
            open_value = request.form.get(f"operating_open_{day_idx}", "08:00")
            close_value = request.form.get(f"operating_close_{day_idx}", "20:00")
            open_hour, _ = _parse_deadline_time(open_value, default_hour=8, default_minute=0)
            close_hour, _ = _parse_deadline_time(close_value, default_hour=20, default_minute=0)
            if close_hour <= open_hour:
                is_open = False
            operating_hours_json[str(day_idx)] = {
                "closed": not is_open,
                "open": _hour_minute_to_hhmm(open_hour, 0),
                "close": _hour_minute_to_hhmm(close_hour, 0),
                "open_hours": list(range(open_hour, close_hour)) if is_open else [],
            }
        operating_hours_json["6"] = {"closed": True, "open": "08:00", "close": "20:00", "open_hours": []}
        payload = {
            "room_buffer_minutes": request.form.get("room_buffer_minutes", "10"),
            "prime_start_hour": prime_start_hour,
            "prime_end_hour": prime_end_hour,
            "operating_start_hour": fallback_open_hour,
            "operating_end_hour": fallback_close_hour,
            "monthly_preference_deadline_day": request.form.get("monthly_preference_deadline_day", "20"),
            "monthly_preference_deadline_hour": pref_deadline_hour,
            "monthly_preference_deadline_minute": pref_deadline_minute,
            "swap_deadline_day": request.form.get("swap_deadline_day", "25"),
            "swap_deadline_hour": swap_deadline_hour,
            "swap_deadline_minute": swap_deadline_minute,
            "operating_hours_json": operating_hours_json,
            "fairness_lookback_months": request.form.get("fairness_lookback_months", "3"),
            "pto_day_minutes": request.form.get("pto_day_minutes", "480"),
            "pto_days_per_year": request.form.get("pto_days_per_year", "10"),
            "pto_waiting_period_days": request.form.get("pto_waiting_period_days", "90"),
            "default_location_id": request.form.get("default_location_id", "").strip() or None,
        }
        _update_staff_scheduling_settings(payload)
        flash("Scheduling settings updated.", "success")
        return redirect(url_for("staff_settings_scheduling", month=selected_month))
    settings = _get_staff_settings()
    prime_calc_summary = settings.get("prime_hours_calc_summary_json") or {}
    prime_calc_at = settings.get("prime_hours_last_calculated_at")
    prime_calc_local = (
        _format_local_display(_utc_naive_to_local_naive(_parse_iso(prime_calc_at))) if prime_calc_at else "-"
    )
    return render_template(
        "staff_settings_scheduling.html",
        settings=settings,
        locations=locations,
        location_map=location_map,
        operating_time_options=_full_day_hour_options_for_ui(),
        fallback_open_time=_hour_minute_to_hhmm(settings.get("operating_start_hour", 8), 0),
        fallback_close_time=_hour_minute_to_hhmm(settings.get("operating_end_hour", 20), 0),
        prime_start_time=_hour_minute_to_hhmm(settings.get("prime_start_hour", 16), 0),
        prime_end_time=_hour_minute_to_hhmm(settings.get("prime_end_hour", 19), 0),
        prime_calc_summary=prime_calc_summary,
        prime_calc_local=prime_calc_local,
        selected_month=selected_month,
        selected_month_locked=_is_preferences_locked(selected_month),
        selected_month_deadline=_preference_deadline_local(selected_month, settings),
        weekday_rows=[(0, "Monday"), (1, "Tuesday"), (2, "Wednesday"), (3, "Thursday"), (4, "Friday"), (5, "Saturday")],
        preference_deadline_time=_hour_minute_to_hhmm(settings.get("monthly_preference_deadline_hour", 17), settings.get("monthly_preference_deadline_minute", 0)),
        swap_deadline_time=_hour_minute_to_hhmm(settings.get("swap_deadline_hour", 17), settings.get("swap_deadline_minute", 0)),
    )


@app.route("/staff/scheduler", methods=["GET", "POST"])
@_require_staff_or_admin
def staff_scheduler():
    selected_from_checkboxes = [m.strip() for m in request.args.getlist("month_option") if m.strip()]
    month = selected_from_checkboxes[0] if selected_from_checkboxes else (request.args.get("month", "").strip() or _month_from_now(1))
    selected_clinician_id = request.args.get("selected_clinician_id", "").strip()
    report = None
    settings = _get_staff_settings()
    clinicians = _get_clinicians(include_inactive=True)
    clinician_map = {c["clinician_id"]: c for c in _get_clinicians(include_inactive=True)}
    month_options = []
    for offset in range(1, 7):
        value = _month_from_now(offset)
        year, mon = value.split("-")
        month_options.append(
            {
                "value": value,
                "label": f"{int(mon):02d}/{year[2:]}",
                "checked": value == month,
            }
        )
    if request.method == "POST":
        month = request.form.get("month", "").strip() or month
        action = request.form.get("action", "").strip()
        if action == "save_step1_preferences":
            clinician_id = request.form.get("clinician_id", "").strip()
            if not clinician_id:
                flash("Choose a clinician before saving preferred days and times.", "error")
                return redirect(url_for("staff_scheduler", month=month))
            if clinician_id not in clinician_map:
                flash("Clinician not found for Step 1 preferences.", "error")
                return redirect(url_for("staff_scheduler", month=month))
            if _is_preferences_locked(month):
                flash("Preferences are locked for this month.", "error")
                return redirect(url_for("staff_scheduler", month=month, selected_clinician_id=clinician_id))

            existing_pref = _list_month_preferences(month).get(clinician_id, _default_preference_for_clinician(clinician_id, month))
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            now_local = _utc_naive_to_local_naive(now_utc)
            payload = dict(existing_pref)
            payload.update(
                {
                    "pref_id": existing_pref.get("pref_id") or f"pref-{uuid.uuid4().hex[:10]}",
                    "clinician_id": clinician_id,
                    "month": month,
                    "submitted_at": now_utc.isoformat(),
                    "is_late": now_local > _preference_deadline_local(month, settings),
                    "preferred_days": _parse_multi("preferred_days"),
                    "preferred_time_blocks": _parse_multi("preferred_time_blocks"),
                    "in_office_location_id": request.form.get("in_office_location_id", "").strip() or None,
                    "in_office_availability_json": _parse_in_office_slots("in_office_slots"),
                }
            )
            _upsert_month_preference(payload)
            flash("Step 1 preferences saved for selected month (including requested day/time slots).", "success")
            return redirect(url_for("staff_scheduler", month=month, selected_clinician_id=clinician_id))
        if action == "auto_populate_month":
            if not _is_preferences_locked(month):
                _lock_preferences_for_month(month)
            result = _run_guardrails_scheduler(
                month,
                publish=True,
                dry_run=False,
                triggered_by="board" if _is_board_authenticated() else "staff",
            )
            if result.get("ok"):
                planned = result.get("summary", {}).get("planned_blocks", 0)
                flash(f"Auto-populated clinician in-office schedule for {month}. Created {planned} blocks.", "success")
            else:
                flash(result.get("message", "Unable to auto-populate monthly schedule."), "error")
            return redirect(url_for("staff_scheduler", month=month))
        if action == "dry_run":
            result = _run_guardrails_scheduler(
                month,
                publish=False,
                dry_run=True,
                triggered_by="board" if _is_board_authenticated() else "staff",
            )
            report = result
            flash(result.get("message", "Dry run complete."), "success" if result.get("ok") else "error")
        if action == "queue_emails":
            count = _queue_schedule_outbox_drafts(month)
            flash(f"Queued {count} schedule email drafts to outbox.", "success")
            return redirect(url_for("staff_scheduler", month=month))
        if action in {"approve_pto", "deny_pto"}:
            request_id = request.form.get("request_id", "").strip()
            note = request.form.get("review_note", "").strip()
            if request_id:
                ok, msg = _review_pto_request(
                    request_id,
                    "approved" if action == "approve_pto" else "denied",
                    reviewed_by="staff",
                    note=note,
                )
                flash(msg, "success" if ok else "error")
            return redirect(url_for("staff_scheduler", month=month))
    preferences = _list_month_preferences(month)
    if not selected_clinician_id and clinicians:
        selected_clinician_id = clinicians[0]["clinician_id"]
    selected_step1_pref = (
        preferences.get(selected_clinician_id, _default_preference_for_clinician(selected_clinician_id, month))
        if selected_clinician_id
        else None
    )
    submitted_display = {}
    for cid, pref in preferences.items():
        raw = pref.get("submitted_at")
        if raw:
            submitted_display[cid] = _format_local_display(_utc_naive_to_local_naive(_parse_iso(raw)))
        else:
            submitted_display[cid] = "-"
    month_state = _get_schedule_month_state(month)
    prefs_locked_display = "No"
    published_display = "No"
    if month_state and month_state.get("preferences_locked_at"):
        prefs_locked_display = _format_local_display(_utc_naive_to_local_naive(_parse_iso(month_state.get("preferences_locked_at"))))
    if month_state and month_state.get("published_at"):
        published_display = _format_local_display(_utc_naive_to_local_naive(_parse_iso(month_state.get("published_at"))))
    pto_requests = _list_pto_requests()
    pto_requests_display = []
    for req in pto_requests:
        row = dict(req)
        for key, out_key in [
            ("created_at", "created_display"),
            ("start_at_utc", "start_display"),
            ("end_at_utc", "end_display"),
            ("reviewed_at", "reviewed_display"),
        ]:
            raw = row.get(key)
            if raw:
                row[out_key] = _format_local_display(_utc_naive_to_local_naive(_parse_iso(raw)))
            else:
                row[out_key] = ""
        pto_requests_display.append(row)

    return render_template(
        "staff_scheduler.html",
        month=month,
        month_options=month_options,
        report=report,
        month_state=month_state,
        prefs_locked_display=prefs_locked_display,
        published_display=published_display,
        settings=settings,
        selected_clinician_id=selected_clinician_id,
        selected_step1_pref=selected_step1_pref,
        weekday_names=["monday", "tuesday", "wednesday", "thursday", "friday", "saturday"],
        time_blocks=["morning", "afternoon", "evening"],
        preference_deadline_local=_preference_deadline_local(month, settings),
        swap_deadline_local=_swap_deadline_local(month, settings),
        preferences=preferences,
        submitted_display=submitted_display,
        clinicians=clinicians,
        clinician_map=clinician_map,
        pto_requests=pto_requests_display,
        count_requested_slots=_count_requested_slots,
        locations=_list_locations(include_inactive=False),
        in_office_calendar=_monthly_in_office_calendar(settings),
        slot_selected=_slot_selected,
        location_map={loc["id"]: loc for loc in _list_locations(include_inactive=True)},
    )


@app.route("/help")
def help_center():
    return render_template("help.html")


@app.route("/staff/locations", methods=["GET", "POST"])
@_require_admin_access
def staff_locations():
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        if action == "create":
            nickname = request.form.get("nickname", "").strip()
            address1 = request.form.get("address1", "").strip()
            city = request.form.get("city", "").strip()
            state = request.form.get("state", "").strip()
            zip_code = request.form.get("zip", "").strip()
            office_count = int(request.form.get("office_count", "0") or 0)
            if not nickname or not address1:
                flash("Nickname and address are required.", "error")
            else:
                _create_location(
                    {
                        "nickname": nickname,
                        "address1": address1,
                        "address2": request.form.get("address2", "").strip(),
                        "city": city,
                        "state": state,
                        "zip": zip_code,
                        "hours_json": _default_location_hours(),
                        "office_count": office_count,
                    }
                )
                flash("Location added.", "success")
            return redirect(url_for("staff_locations"))
        if action == "archive":
            location_id = request.form.get("location_id", "").strip()
            if location_id:
                _remove_location(location_id)
                flash("Location archived.", "success")
            return redirect(url_for("staff_locations"))
        if action == "delete_archived":
            location_id = request.form.get("location_id", "").strip()
            if location_id:
                ok, msg = _delete_archived_location(location_id)
                flash(msg, "success" if ok else "error")
            return redirect(url_for("staff_locations"))

    locations = _list_locations(include_inactive=True)
    active_locations = [loc for loc in locations if loc["is_active"]]
    archived_locations = [loc for loc in locations if not loc["is_active"]]
    return render_template(
        "staff_locations.html",
        active_locations=active_locations,
        archived_locations=archived_locations,
    )


@app.route("/settings/office-hours", methods=["GET", "POST"])
@_require_admin_access
def settings_office_hours():
    locations = _list_locations(include_inactive=False)
    selected_location_id = request.args.get("location_id", "").strip() or (locations[0]["id"] if locations else "")
    selected_location = None
    for location in locations:
        if location["id"] == selected_location_id:
            selected_location = location
            break
    if request.method == "POST":
        location_id = request.form.get("location_id", "").strip()
        location_map = {loc["id"]: loc for loc in _list_locations(include_inactive=True)}
        current = location_map.get(location_id)
        if current:
            hours_json = current["hours_json"]
            for day_idx in range(7):
                open_hours = []
                for hour in range(24):
                    if request.form.get(f"slot_{day_idx}_{hour}") == "on":
                        open_hours.append(hour)
                if open_hours:
                    open_time = f"{open_hours[0]:02d}:00"
                    close_time = f"{min(24, open_hours[-1] + 1):02d}:00"
                else:
                    open_time = "09:00"
                    close_time = "17:00"
                hours_json[str(day_idx)] = {
                    "closed": len(open_hours) == 0,
                    "open": open_time,
                    "close": close_time,
                    "open_hours": open_hours,
                }
            _update_location_hours(location_id, hours_json)
            flash("Office hours updated.", "success")
        return redirect(url_for("settings_office_hours", location_id=location_id))
    day_open_hours = {str(day_idx): [] for day_idx in range(7)}
    if selected_location:
        for day_idx in range(7):
            cfg = selected_location["hours_json"].get(str(day_idx), {})
            day_open_hours[str(day_idx)] = _get_open_hours_for_day(cfg)
    return render_template(
        "settings_office_hours.html",
        locations=locations,
        selected_location_id=selected_location_id,
        selected_location=selected_location,
        weekday_names=WEEKDAY_NAMES,
        hour_options=list(range(24)),
        day_open_hours=day_open_hours,
    )


@app.route("/staff/offices", methods=["GET", "POST"])
@_require_admin_access
def staff_offices():
    locations = _list_locations(include_inactive=False)
    selected_location_id = request.args.get("location_id", "").strip() or (locations[0]["id"] if locations else "")
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        selected_location_id = request.form.get("location_id", "").strip() or selected_location_id
        if action == "set_count":
            active_count = request.form.get("active_count", "0")
            _set_office_count_for_location(selected_location_id, active_count)
            flash("Office count updated.", "success")
            return redirect(url_for("staff_offices", location_id=selected_location_id))
        if action == "rename":
            office_id = request.form.get("office_id", "").strip()
            name = request.form.get("name", "").strip()
            if office_id and name:
                _rename_office(office_id, name)
                flash("Office renamed.", "success")
            return redirect(url_for("staff_offices", location_id=selected_location_id))
        if action == "nickname":
            office_id = request.form.get("office_id", "").strip()
            nickname = request.form.get("nickname", "").strip()
            if office_id and nickname:
                _rename_office_nickname(office_id, nickname)
                flash("Office nickname updated.", "success")
            return redirect(url_for("staff_offices", location_id=selected_location_id))
        if action == "toggle":
            office_id = request.form.get("office_id", "").strip()
            is_active = request.form.get("is_active") == "1"
            if office_id:
                _toggle_office_active(office_id, is_active)
                flash("Office status updated.", "success")
            return redirect(url_for("staff_offices", location_id=selected_location_id))
        if action == "room_type":
            office_id = request.form.get("office_id", "").strip()
            room_type = request.form.get("room_type", "standard").strip()
            if office_id and room_type:
                _set_office_room_type(office_id, room_type)
                flash("Office room type updated.", "success")
            return redirect(url_for("staff_offices", location_id=selected_location_id))

    offices = _list_offices_for_location(selected_location_id) if selected_location_id else []
    active_count = len([o for o in offices if o["is_active"]])
    return render_template(
        "staff_offices.html",
        locations=locations,
        selected_location_id=selected_location_id,
        offices=offices,
        active_count=active_count,
        room_types=OFFICE_ROOM_TYPES,
    )


@app.route("/clinicians/<clinician_id>/remove", methods=["POST"])
@_require_admin_access
def clinician_remove(clinician_id):
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE ClinicianProfiles SET is_active = 0, is_accepting_new_clients = 0, last_updated = ? WHERE clinician_id = ?",
        (datetime.now(timezone.utc).isoformat(), clinician_id),
    )
    conn.commit()
    conn.close()
    flash("Clinician archived.", "success")
    return redirect(url_for("clinicians"))


@app.route("/clinicians/<clinician_id>/restore", methods=["POST"])
@_require_admin_access
def clinician_restore(clinician_id):
    conn = db_conn()
    db_execute(
        conn,
        "UPDATE ClinicianProfiles SET is_active = 1, last_updated = ? WHERE clinician_id = ?",
        (datetime.now(timezone.utc).isoformat(), clinician_id),
    )
    conn.commit()
    conn.close()
    flash("Clinician restored.", "success")
    return redirect(url_for("clinicians"))


@app.route("/staff/schedule/rooms", methods=["GET", "POST"])
@_require_admin_or_board_access
def staff_rooms_scheduler():
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        if action == "create_event":
            start_local_input = request.form.get("start_at_utc", "").strip()
            end_local_input = request.form.get("end_at_utc", "").strip()
            start_at_utc = _local_input_to_utc_iso(start_local_input)
            end_at_utc = _local_input_to_utc_iso(end_local_input)
            location_id = request.form.get("location_id", "").strip()
            clinician_id = request.form.get("clinician_id", "").strip() or None
            override_out_of_office = request.form.get("override_out_of_office") == "on"
            override_note = request.form.get("override_note", "").strip()
            if not start_at_utc or not end_at_utc or not location_id:
                flash("Start time, end time, and location are required.", "error")
            else:
                out_of_office_flag = False
                out_of_office_reason = None
                assigned_clinician = _get_clinician_by_id(clinician_id) if clinician_id else None
                if assigned_clinician and request.form.get("event_type", "session").strip() == "session":
                    covered, reason = is_clinician_scheduled_in_office(
                        clinician_id=clinician_id,
                        location_id=location_id,
                        start_at_utc=_parse_iso(start_at_utc),
                        end_at_utc=_parse_iso(end_at_utc),
                    )
                    if not covered:
                        out_of_office_flag = True
                        out_of_office_reason = reason
                        if not override_out_of_office:
                            flash(
                                f"Clinician not scheduled in-office: {reason}. "
                                "Check override and resubmit to continue.",
                                "error",
                            )
                            return redirect(url_for("staff_rooms_scheduler"))

                created_event_id = _create_schedule_event(
                    {
                        "event_type": request.form.get("event_type", "session").strip(),
                        "clinician_id": clinician_id,
                        "session_format": None,
                        "client_ref": request.form.get("client_ref", "").strip() or None,
                        "location_id": location_id,
                        "office_id": request.form.get("office_id", "").strip() or None,
                        "start_at_utc": start_at_utc,
                        "end_at_utc": end_at_utc,
                        "title": request.form.get("title", "").strip() or None,
                        "notes": request.form.get("notes", "").strip() or None,
                        "out_of_office_flag": out_of_office_flag,
                        "out_of_office_override": override_out_of_office,
                        "out_of_office_reason": override_note or out_of_office_reason,
                    }
                )
                if override_out_of_office and out_of_office_flag:
                    _record_override_audit(created_event_id, override_note or out_of_office_reason or "Out-of-office override during event creation.")
                flash("Schedule event created.", "success")
            return redirect(url_for("staff_rooms_scheduler"))
        if action == "assign_office":
            event_id = request.form.get("event_id", "").strip()
            office_id = request.form.get("office_id", "").strip()
            override_out_of_office = request.form.get("override_out_of_office") == "on"
            override_note = request.form.get("override_note", "").strip()
            success, message = _assign_office_to_event(
                event_id,
                office_id,
                override_out_of_office=override_out_of_office,
                override_note=override_note,
            )
            flash(message, "success" if success else "error")
            return redirect(url_for("staff_rooms_scheduler"))
        if action == "unlock_event":
            event_id = request.form.get("event_id", "").strip()
            note = request.form.get("unlock_note", "").strip()
            if event_id and _unlock_schedule_event(event_id, note):
                flash("Event unlocked.", "success")
            else:
                flash("Unable to unlock event.", "error")
            return redirect(url_for("staff_rooms_scheduler"))
        if action in {"auto_assign", "auto_assign_day"}:
            location_id = request.form.get("location_id", "").strip()
            if not location_id:
                flash("Choose a location before auto-assigning.", "error")
                return redirect(url_for("staff_rooms_scheduler"))
            week_span = int(request.form.get("week_span", "1") or 1)
            start_date = datetime.strptime(request.form.get("start_monday"), "%Y-%m-%d").date()
            range_start_local = datetime.combine(start_date, datetime.min.time())
            if action == "auto_assign_day":
                range_end_local = range_start_local + timedelta(days=1)
            else:
                range_end_local = range_start_local + timedelta(days=7 * week_span)
            dry_run = request.form.get("dry_run") == "on"
            result = _auto_assign_rooms(
                location_id=location_id,
                range_start_utc=_local_naive_to_utc_naive(range_start_local),
                range_end_utc=_local_naive_to_utc_naive(range_end_local),
                dry_run=dry_run,
            )
            flash(
                f"Auto-assign complete: {result['stats']['assignedCount']} assigned, "
                f"{result['stats']['unassignedCount']} unassigned.",
                "success",
            )
            session["auto_assign_result"] = result
            return redirect(
                url_for(
                    "staff_rooms_scheduler",
                    location_id=location_id,
                    weeks=week_span,
                    start_monday=start_date.isoformat(),
                )
            )

    locations = _list_locations(include_inactive=False)
    selected_location_ids = [value.strip() for value in request.args.getlist("location_id") if value.strip()]
    if not selected_location_ids and locations:
        selected_location_ids = [locations[0]["id"]]
    month_options = [int(value) for value in request.args.getlist("months") if value.isdigit() and int(value) in {1, 2, 3, 4}]
    selected_month_span = max(month_options) if month_options else 1
    week_options = [int(value) for value in request.args.getlist("weeks") if value.isdigit() and int(value) in {1, 2, 4}]
    week_span = max(week_options) if week_options else 1
    start_date_raw = request.args.get("start_monday", "").strip()
    if start_date_raw:
        try:
            start_monday = datetime.strptime(start_date_raw, "%Y-%m-%d").date()
        except ValueError:
            start_monday = _start_of_week(datetime.utcnow().date())
    else:
        start_monday = _start_of_week(datetime.utcnow().date())
    start_monday = _start_of_week(start_monday)

    offices_by_location = {loc["id"]: _list_offices_for_location(loc["id"]) for loc in locations}
    office_filter_options = []
    for location_id in selected_location_ids:
        location = next((loc for loc in locations if loc["id"] == location_id), None)
        if not location:
            continue
        for office in offices_by_location.get(location_id, []):
            if not office["is_active"]:
                continue
            office_filter_options.append(
                {
                    "id": office["id"],
                    "label": office["nickname"],
                    "location_id": location_id,
                    "location_label": location["nickname"],
                }
            )
    available_office_ids = {opt["id"] for opt in office_filter_options}
    selected_office_args = [value.strip() for value in request.args.getlist("office_id") if value.strip()]
    office_filter_all = (not selected_office_args) or ("all" in selected_office_args)
    if office_filter_all:
        selected_office_ids = sorted(available_office_ids)
    else:
        selected_office_ids = sorted([oid for oid in selected_office_args if oid in available_office_ids])

    range_start = datetime.combine(start_monday, datetime.min.time())
    range_end = datetime.combine(start_monday + timedelta(days=7 * week_span), datetime.min.time())
    all_events = _list_schedule_events(start_at=range_start, end_at=range_end)
    events = [event for event in all_events if event["location_id"] in selected_location_ids]

    warnings = []
    for event in events:
        if event["event_type"] == "session" and event["clinician_id"] and _get_clinician_by_id(event["clinician_id"]):
            covered, reason = is_clinician_scheduled_in_office(
                event["clinician_id"],
                event["location_id"],
                _parse_iso(event["start_at_utc"]),
                _parse_iso(event["end_at_utc"]),
            )
            event["out_of_office_flag"] = not covered
            event["out_of_office_reason"] = reason if not covered else None
            if not covered:
                warnings.append({"eventId": event["id"], "reason": reason})

    return render_template(
        "staff_rooms_scheduler.html",
        events=events,
        locations=locations,
        selected_location_ids=selected_location_ids,
        office_filter_options=office_filter_options,
        selected_office_ids=selected_office_ids,
        office_filter_all=office_filter_all,
        selected_month_options=month_options or [selected_month_span],
        week_span=week_span,
        start_monday=start_monday.isoformat(),
        offices_by_location=offices_by_location,
        clinicians=_get_clinicians(),
        room_schedulers=_list_room_schedulers(),
        event_types=[event_type for event_type in EVENT_TYPES if event_type not in {"in_office_block", "PTO"}],
        settings=_get_staff_settings(),
        warnings=warnings,
        auto_assign_result=session.pop("auto_assign_result", None),
    )


@app.route("/staff/schedule/rooms/auto-assign", methods=["POST"])
@_require_admin_access
def staff_rooms_auto_assign_api():
    payload = request.get_json(silent=True) or {}
    location_id = (payload.get("locationId") or "").strip()
    range_start = payload.get("rangeStartUtc")
    range_end = payload.get("rangeEndUtc")
    dry_run = bool(payload.get("dryRun", False))
    if not location_id or not range_start or not range_end:
        return jsonify({"ok": False, "error": "locationId, rangeStartUtc, and rangeEndUtc are required."}), 400
    try:
        result = _auto_assign_rooms(
            location_id=location_id,
            range_start_utc=_parse_iso(range_start),
            range_end_utc=_parse_iso(range_end),
            dry_run=dry_run,
        )
        return jsonify({"ok": True, **result})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/office-calendar", methods=["GET"])
@_require_admin_or_board_or_clinician
def office_calendar():
    locations = _list_locations(include_inactive=False)
    selected_location_ids = [value.strip() for value in request.args.getlist("location_id") if value.strip()]
    if not selected_location_ids and locations:
        selected_location_ids = [locations[0]["id"]]

    month_options = [int(value) for value in request.args.getlist("months") if value.isdigit() and int(value) in {1, 2, 3, 4}]
    month_span = max(month_options) if month_options else 1
    start_month = request.args.get("start_month", "").strip() or _month_from_now(0)

    offices_by_location = {loc["id"]: _list_offices_for_location(loc["id"]) for loc in locations}
    office_filter_options = []
    for location_id in selected_location_ids:
        location = next((loc for loc in locations if loc["id"] == location_id), None)
        if not location:
            continue
        for office in offices_by_location.get(location_id, []):
            if not office["is_active"]:
                continue
            office_filter_options.append(
                {
                    "id": office["id"],
                    "label": office["nickname"],
                    "location_id": location_id,
                    "location_label": location["nickname"],
                }
            )
    available_office_ids = {opt["id"] for opt in office_filter_options}
    selected_office_args = [value.strip() for value in request.args.getlist("office_id") if value.strip()]
    office_filter_all = (not selected_office_args) or ("all" in selected_office_args)
    if office_filter_all:
        selected_office_ids = sorted(available_office_ids)
    else:
        selected_office_ids = sorted([oid for oid in selected_office_args if oid in available_office_ids])

    charts = []
    for offset in range(month_span):
        month_value = _shift_month(start_month, offset)
        month_start_local, month_end_local = _month_bounds_local(month_value)
        start_monday = _start_of_week(month_start_local.date())
        days_cover = (month_end_local.date() - start_monday).days
        week_span_for_month = max(1, (days_cover + 6) // 7)
        for location_id in selected_location_ids:
            location = next((loc for loc in locations if loc["id"] == location_id), None)
            if not location:
                continue
            selected_for_location = [opt["id"] for opt in office_filter_options if opt["location_id"] == location_id and opt["id"] in set(selected_office_ids)]
            chart_data = _build_office_chart(
                location_id=location_id,
                week_span=week_span_for_month,
                start_monday=start_monday,
                selected_office_ids=selected_for_location,
            )
            charts.append(
                {
                    "month_label": month_start_local.strftime("%B %Y"),
                    "location": location,
                    **chart_data,
                }
            )

    return render_template(
        "office_calendar.html",
        charts=charts,
        locations=locations,
        selected_location_ids=selected_location_ids,
        office_filter_options=office_filter_options,
        selected_office_ids=selected_office_ids,
        office_filter_all=office_filter_all,
        selected_month_options=month_options or [month_span],
        start_month=start_month,
    )


@app.route("/staff/outbox", methods=["GET", "POST"])
@_require_admin_or_board_access
def staff_outbox():
    is_board_user = _is_board_authenticated() and not _is_admin_authenticated()

    def _is_board_outbox_item(item):
        ref = str(item.get("related_match_record_id") or "")
        email_type = str(item.get("email_type") or "")
        return (ref.startswith("board:") or ref.startswith("board_all:")) and email_type in {key for key, _ in BOARD_EMAIL_GRID_TYPES}

    mailto_urls = []
    intake_context = request.args.get("intake_id", "").strip()
    if is_board_user:
        intake_context = ""
    edit_id = request.args.get("edit_id", "").strip()
    edit_item = _get_outbox_item(edit_id) if edit_id else None
    if is_board_user and edit_item and not _is_board_outbox_item(edit_item):
        edit_item = None
    board_rows = [person for person in _list_room_schedulers() if person.get("email")]
    board_sent_matrix = _sent_board_email_matrix()
    sent_types = _sent_email_types_for_intake(intake_context) if intake_context else set()
    available_email_types = [email_type for email_type in EMAIL_TYPES if email_type not in sent_types] or ["other"]
    templates = _email_templates()
    creator_role = "board" if is_board_user else "staff"
    board_template_keys = {key for key, _ in BOARD_EMAIL_GRID_TYPES}
    if is_board_user:
        templates = {key: value for key, value in templates.items() if key in board_template_keys}
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        selected_ids = [v for v in request.form.getlist("selected_ids") if v]
        editable_actions_for_board = {"board_grid_send_selected", "board_grid_send_all", "open_selected", "mark_sent", "cancel", "delete_selected"}
        if is_board_user and action not in editable_actions_for_board:
            flash("Board access is limited to Board of Directors email actions.", "error")
            return redirect(url_for("staff_outbox"))

        allowed_item_ids = {
            item["id"] for item in _list_outbox_items() if (not is_board_user) or _is_board_outbox_item(item)
        }
        selected_ids = [item_id for item_id in selected_ids if item_id in allowed_item_ids]

        if action == "update_template":
            template_key = request.form.get("template_key", "").strip()
            subject = request.form.get("template_subject", "").strip()
            body = request.form.get("template_body", "").strip()
            if is_board_user:
                flash("Board template editing is not available.", "error")
                return redirect(url_for("staff_outbox"))
            if template_key not in EMAIL_TYPES:
                flash("Unknown template type.", "error")
            else:
                _save_email_template(template_key, subject, body)
                flash(f"Template updated for {template_key}.", "success")
            return redirect(url_for("staff_outbox", intake_id=intake_context) if intake_context else url_for("staff_outbox"))
        if action == "grid_send_selected":
            selected_cells = [v for v in request.form.getlist("grid_selected") if v]
            templates = _email_templates()
            active_items = _list_outbox_items()
            opened_ids = []
            for cell in selected_cells:
                try:
                    intake_id, email_type = cell.split("|", 1)
                except ValueError:
                    continue
                if (intake_id, email_type) in _sent_email_matrix():
                    continue
                client_row = next((c for c in _list_client_directory() if c.get("intake_id") == intake_id), None)
                if not client_row or not client_row.get("client_email"):
                    continue
                template = templates.get(email_type, {"subject": "", "body": ""})
                existing = next(
                    (
                        item
                        for item in active_items
                        if item.get("related_intake_id") == intake_id
                        and item.get("email_type") == email_type
                        and item.get("to_email") == client_row["client_email"]
                    ),
                    None,
                )
                if existing:
                    opened_ids.append(existing["id"])
                    mailto_urls.append(
                        _make_mailto_url(
                            existing["to_email"],
                            existing["subject"],
                            existing["body_text"],
                            cc=existing.get("cc_email"),
                            bcc=existing.get("bcc_email"),
                        )
                    )
                    continue
                _create_outbox_item(
                    {
                        "created_by": "staff",
                        "related_intake_id": intake_id,
                        "related_match_record_id": None,
                        "email_type": email_type,
                        "to_email": client_row["client_email"],
                        "cc_email": None,
                        "bcc_email": None,
                        "subject": template.get("subject", ""),
                        "body_text": template.get("body", ""),
                    }
                )
                latest = _list_outbox_items()
                created = next(
                    (
                        item
                        for item in latest
                        if item.get("related_intake_id") == intake_id
                        and item.get("email_type") == email_type
                        and item.get("to_email") == client_row["client_email"]
                    ),
                    None,
                )
                if created:
                    opened_ids.append(created["id"])
                    mailto_urls.append(
                        _make_mailto_url(
                            created["to_email"],
                            created["subject"],
                            created["body_text"],
                            cc=created.get("cc_email"),
                            bcc=created.get("bcc_email"),
                        )
                    )
            if opened_ids:
                _update_outbox_status(opened_ids, "opened")
                flash("Drafts opened in Mail. After sending, mark them sent in Draft Queue so the grid stays checked.", "success")
            else:
                flash("No unsent client emails were selected.", "error")
        if action in {"board_grid_send_selected", "board_grid_send_all"}:
            selected_cells = [v for v in request.form.getlist("board_grid_selected") if v]
            if action == "board_grid_send_all":
                target_type = request.form.get("board_email_type", "").strip()
                board_people = [p for p in _list_room_schedulers() if p.get("email")]
                recipient_list = ",".join([p["email"] for p in board_people])
                forced_subjects = {
                    "board_update": "update",
                    "board_meeting": "board meeting",
                    "board_vote": "vote",
                }
                if not target_type:
                    flash("Choose a board email type first.", "error")
                    selected_cells = []
                elif not recipient_list:
                    flash("No board members with email addresses were found.", "error")
                    selected_cells = []
                else:
                    board_ref = f"board_all:{target_type}"
                    template = templates.get(target_type, {"subject": "", "body": ""})
                    forced_subject = forced_subjects.get(target_type, template.get("subject", ""))
                    existing = next(
                        (
                            item
                            for item in _list_outbox_items()
                            if item.get("related_match_record_id") == board_ref
                            and item.get("email_type") == target_type
                            and item.get("to_email") == recipient_list
                        ),
                        None,
                    )
                    if existing:
                        _update_outbox_item(
                            existing["id"],
                            {
                                "related_intake_id": None,
                                "related_match_record_id": board_ref,
                                "email_type": target_type,
                                "to_email": recipient_list,
                                "cc_email": None,
                                "bcc_email": None,
                                "subject": forced_subject,
                                "body_text": template.get("body", ""),
                            },
                        )
                        _update_outbox_status([existing["id"]], "opened")
                        mailto_urls.append(
                            _make_mailto_url(
                                existing["to_email"],
                                forced_subject,
                                template.get("body", ""),
                                cc=existing.get("cc_email"),
                                bcc=existing.get("bcc_email"),
                            )
                        )
                    else:
                        _create_outbox_item(
                            {
                                "created_by": creator_role,
                                "related_intake_id": None,
                                "related_match_record_id": board_ref,
                                "email_type": target_type,
                                "to_email": recipient_list,
                                "cc_email": None,
                                "bcc_email": None,
                                "subject": forced_subject,
                                "body_text": template.get("body", ""),
                            }
                        )
                        created = next(
                            (
                                item
                                for item in _list_outbox_items()
                                if item.get("related_match_record_id") == board_ref
                                and item.get("email_type") == target_type
                                and item.get("to_email") == recipient_list
                            ),
                            None,
                        )
                        if created:
                            _update_outbox_status([created["id"]], "opened")
                            mailto_urls.append(
                                _make_mailto_url(
                                    created["to_email"],
                                    forced_subject,
                                    template.get("body", ""),
                                    cc=created.get("cc_email"),
                                    bcc=created.get("bcc_email"),
                                )
                            )
                    flash("Opened one board email draft addressed to all board members for that type.", "success")
                    selected_cells = []
            active_items = _list_outbox_items()
            board_sent_now = _sent_board_email_matrix()
            board_people_map = {p["scheduler_id"]: p for p in _list_room_schedulers()}
            opened_ids = []
            for cell in selected_cells:
                try:
                    scheduler_id, email_type = cell.split("|", 1)
                except ValueError:
                    continue
                board_ref = f"board:{scheduler_id}"
                if (board_ref, email_type) in board_sent_now:
                    continue
                person = board_people_map.get(scheduler_id)
                if not person or not person.get("email"):
                    continue
                template = templates.get(email_type, {"subject": "", "body": ""})
                existing = next(
                    (
                        item
                        for item in active_items
                        if item.get("related_match_record_id") == board_ref
                        and item.get("email_type") == email_type
                        and item.get("to_email") == person["email"]
                    ),
                    None,
                )
                if existing:
                    opened_ids.append(existing["id"])
                    mailto_urls.append(
                        _make_mailto_url(
                            existing["to_email"],
                            existing["subject"],
                            existing["body_text"],
                            cc=existing.get("cc_email"),
                            bcc=existing.get("bcc_email"),
                        )
                    )
                    continue
                _create_outbox_item(
                    {
                        "created_by": creator_role,
                        "related_intake_id": None,
                        "related_match_record_id": board_ref,
                        "email_type": email_type,
                        "to_email": person["email"],
                        "cc_email": None,
                        "bcc_email": None,
                        "subject": template.get("subject", ""),
                        "body_text": template.get("body", ""),
                    }
                )
                latest = _list_outbox_items()
                created = next(
                    (
                        item
                        for item in latest
                        if item.get("related_match_record_id") == board_ref
                        and item.get("email_type") == email_type
                        and item.get("to_email") == person["email"]
                    ),
                    None,
                )
                if created:
                    opened_ids.append(created["id"])
                    mailto_urls.append(
                        _make_mailto_url(
                            created["to_email"],
                            created["subject"],
                            created["body_text"],
                            cc=created.get("cc_email"),
                            bcc=created.get("bcc_email"),
                        )
                    )
            if opened_ids:
                _update_outbox_status(opened_ids, "opened")
                flash("Board email drafts opened in Mail. Mark them sent in Draft Queue after sending.", "success")
            elif action == "board_grid_send_selected":
                flash("No unsent board emails were selected.", "error")

        if action in {"create", "update"}:
            to_email = request.form.get("to_email", "").strip()
            subject = request.form.get("subject", "").strip()
            body_text = request.form.get("body_text", "").strip()
            related_intake_id = request.form.get("related_intake_id", "").strip() or None
            email_type = request.form.get("email_type", "other").strip()
            draft_id = request.form.get("draft_id", "").strip()
            if not to_email or not subject or not body_text:
                flash("To, subject, and body are required.", "error")
            else:
                sent_types_for_intake = _sent_email_types_for_intake(related_intake_id)
                if related_intake_id and email_type in sent_types_for_intake and action == "create":
                    flash(
                        f"Email type '{email_type}' was already marked sent for intake {related_intake_id}.",
                        "error",
                    )
                else:
                    payload = {
                        "created_by": creator_role,
                        "related_intake_id": related_intake_id,
                        "related_match_record_id": request.form.get("related_match_record_id", "").strip() or None,
                        "email_type": email_type,
                        "to_email": to_email,
                        "cc_email": request.form.get("cc_email", "").strip() or None,
                        "bcc_email": request.form.get("bcc_email", "").strip() or None,
                        "subject": subject,
                        "body_text": body_text,
                    }
                    if action == "update" and draft_id:
                        _update_outbox_item(draft_id, payload)
                        flash("Draft updated.", "success")
                    else:
                        _create_outbox_item(payload)
                        flash("Draft added to outbox.", "success")
            redirect_intake = request.form.get("related_intake_id", "").strip()
            if redirect_intake:
                return redirect(url_for("staff_outbox", intake_id=redirect_intake))
            return redirect(url_for("staff_outbox"))

        if action == "open_selected" and selected_ids:
            items = [item for item in _list_outbox_items() if item["id"] in selected_ids and ((not is_board_user) or _is_board_outbox_item(item))]
            _update_outbox_status(selected_ids, "opened")
            mailto_urls = [
                _make_mailto_url(
                    it["to_email"],
                    it["subject"],
                    it["body_text"],
                    cc=it.get("cc_email"),
                    bcc=it.get("bcc_email"),
                )
                for it in items
            ]
            flash("Prepared selected drafts for your mail client.", "success")
        elif action == "mark_sent" and selected_ids:
            _update_outbox_status(selected_ids, "marked_sent")
            flash("Selected drafts marked as sent.", "success")
        elif action == "cancel" and selected_ids:
            _update_outbox_status(selected_ids, "cancelled")
            flash("Selected drafts cancelled.", "success")
        elif action == "delete_selected" and selected_ids:
            _delete_outbox_items(selected_ids)
            flash("Selected drafts deleted from queue.", "success")
        elif action in {"open_selected", "mark_sent", "cancel", "delete_selected"}:
            flash("Select at least one outbox item first.", "error")

    return render_template(
        "staff_outbox.html",
        items=[item for item in _list_outbox_items() if (not is_board_user) or _is_board_outbox_item(item)],
        sent_items=[item for item in _list_outbox_sent_items() if (not is_board_user) or _is_board_outbox_item(item)],
        mailto_urls=mailto_urls,
        email_types=available_email_types,
        email_statuses=EMAIL_STATUSES,
        intake_context=intake_context,
        edit_item=edit_item,
        templates=templates,
        client_rows=[] if is_board_user else _list_client_directory(),
        sent_matrix=_sent_email_matrix(),
        board_rows=board_rows,
        board_mapping=BOARD_EMAIL_GRID_TYPES,
        board_sent_matrix=board_sent_matrix,
        is_board_user=is_board_user,
    )


@app.route("/questionnaires", methods=["GET", "POST"])
@_require_admin_access
def questionnaires():
    bank = _load_question_bank()
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        target = request.form.get("target", "").strip().lower()
        if target not in {"client", "clinician"}:
            flash("Choose client or clinician question set.", "error")
            return redirect(url_for("questionnaires"))

        if action == "add":
            prompt = request.form.get("prompt", "").strip()
            section = request.form.get("section", "").strip()
            qtype = request.form.get("question_type", "").strip().lower()
            options = _parse_options(request.form.get("options", ""))
            required = request.form.get("required", "yes") == "yes"

            if not prompt:
                flash("Question text is required.", "error")
                return redirect(url_for("questionnaires"))
            if not section:
                flash("Section is required.", "error")
                return redirect(url_for("questionnaires"))
            if qtype not in QUESTION_TYPES:
                flash("Invalid question type.", "error")
                return redirect(url_for("questionnaires"))

            bank[target].append(
                {
                    "id": f"{target}-{uuid.uuid4().hex[:8]}",
                    "section": section,
                    "type": qtype,
                    "prompt": prompt,
                    "options": options,
                    "required": required,
                }
            )
            _save_question_bank(bank)
            flash("Question added.", "success")
            return redirect(url_for("questionnaires"))

        if action == "edit":
            question_id = request.form.get("question_id", "").strip()
            prompt = request.form.get("prompt", "").strip()
            section = request.form.get("section", "").strip()
            qtype = request.form.get("question_type", "").strip().lower()
            options = _parse_options(request.form.get("options", ""))
            required = request.form.get("required", "yes") == "yes"

            found = False
            for idx, question in enumerate(bank[target]):
                if question.get("id") == question_id:
                    if not prompt:
                        flash("Question text is required.", "error")
                        return redirect(url_for("questionnaires"))
                    bank[target][idx] = {
                        **question,
                        "section": section or question.get("section", "General"),
                        "type": qtype if qtype in QUESTION_TYPES else question.get("type", "text"),
                        "prompt": prompt,
                        "options": options,
                        "required": required,
                    }
                    found = True
                    break

            if not found:
                flash("Question not found.", "error")
                return redirect(url_for("questionnaires"))

            _save_question_bank(bank)
            flash("Question updated.", "success")
            return redirect(url_for("questionnaires"))

        flash("Unknown action.", "error")
        return redirect(url_for("questionnaires"))

    bank = _load_question_bank()
    client_questions = bank.get("client", [])
    clinician_questions = bank.get("clinician", [])
    return render_template(
        "questionnaires.html",
        client_question_rows=client_questions,
        clinician_question_rows=clinician_questions,
        question_sections=QUESTION_SECTIONS,
        question_types=QUESTION_TYPES,
    )


@app.route("/clinicians")
@_require_admin_access
def clinicians():
    all_rows = _get_clinicians(include_inactive=True)
    active_rows = [c for c in all_rows if c.get("is_active")]
    archived_rows = [c for c in all_rows if not c.get("is_active")]
    return render_template(
        "clinicians.html",
        active_clinicians=active_rows,
        archived_clinicians=archived_rows,
        client_counts=_clinician_client_counts(),
    )


@app.route("/clinicians/new", methods=["GET", "POST"])
@_require_staff_or_admin
def clinician_new():
    if request.method == "POST":
        profile = _parse_clinician_form()
        if not profile["name"]:
            flash("Name is required.", "error")
        elif not (profile.get("license_type") or "").strip():
            flash("License type is required.", "error")
        else:
            _upsert_clinician(profile)
            sent, mode = _send_clinician_screener_thank_you(profile)
            if mode == "sent":
                flash("Clinician profile saved. Thank-you email sent to clinician.", "success")
            elif mode == "logged":
                flash("Clinician profile saved. Thank-you email prepared (logged locally because SMTP is not configured).", "success")
            else:
                flash("Clinician profile saved. Add clinician email to auto-send thank-you.", "success")
            return redirect(url_for("clinicians"))

    return render_template(
        "clinician_form.html",
        concerns=CONCERN_TAXONOMY,
        experience_tags=EXPERIENCE_TAGS,
        blocks=AVAILABILITY_BLOCKS,
        license_types=LICENSE_TYPES,
        languages=_get_language_options(),
    )


@app.route("/administration/clinicians/<clinician_id>/schedule")
@_require_admin_access
def admin_clinician_schedule(clinician_id):
    clinician = _get_clinician_by_id(clinician_id)
    if not clinician:
        flash("Clinician not found.", "error")
        return redirect(url_for("clinicians"))
    month = request.args.get("month", "").strip() or _month_from_now(0)
    events = _list_clinician_events_for_month(clinician_id, month)
    settings = _get_staff_settings()
    return render_template(
        "clinician_schedule.html",
        clinician=clinician,
        month=month,
        events=events,
        own_blocks=[],
        target_blocks=[],
        swaps=[],
        incoming_swaps=[],
        clinician_map={c["clinician_id"]: c for c in _get_clinicians(include_inactive=True)},
        swap_deadline_local=_swap_deadline_local(month, settings),
        swap_window_open=False,
        hour_options=[],
    )


@app.route("/intake/new", methods=["GET", "POST"])
def intake_new():
    if request.method == "POST":
        clinicians = _get_clinicians()
        if not clinicians:
            flash("No clinician profiles found. Add clinician profiles first.", "error")
            return redirect(url_for("clinician_new"))

        client = _parse_client_form()
        if not client.get("client_name"):
            flash("Name is required.", "error")
            return redirect(url_for("intake_new"))
        if not client.get("client_email"):
            flash("Email is required.", "error")
            return redirect(url_for("intake_new"))

        intake_id = f"intk-{uuid.uuid4().hex[:12]}"
        _upsert_client_directory(intake_id, client.get("client_name"), client.get("client_email"))

        _save_transient_screener(
            intake_id,
            client,
            datetime.now(timezone.utc) + timedelta(hours=TRANSIENT_TTL_HOURS),
        )

        result = match_client_to_clinicians(client, clinicians, top_n=TOP_N)
        metadata = minimal_client_metadata(client)

        notification_status = "none"
        if result["status"] == "routed_to_triage":
            staff_email = os.getenv("TRIAGE_STAFF_EMAIL")
            if staff_email:
                body = (
                    f"Triage Needed\nIntake ID: {intake_id}\n"
                    f"Flags: {json.dumps(metadata.get('safety_routing_flags', {}), ensure_ascii=True)}\n"
                    "No raw screener answers were stored."
                )
                _log_or_send_email(staff_email, f"Triage Needed: {intake_id}", body)
                notification_status = "emailed_staff"

        _save_match_record(intake_id, metadata, result["ranked"], result["status"], notification_status)
        return redirect(url_for("match_detail", intake_id=intake_id))

    return render_template(
        "client_screener.html",
        concerns=CONCERN_TAXONOMY,
        experience_tags=EXPERIENCE_TAGS,
        blocks=AVAILABILITY_BLOCKS,
        languages=_get_language_options(),
    )


@app.route("/matches")
@_require_staff_or_admin
def matches_list():
    rows = _list_match_records()
    selected_statuses = [value.strip().lower() for value in request.args.getlist("status") if value.strip()]
    selected_states = [value.strip().upper() for value in request.args.getlist("state") if value.strip()]
    if selected_statuses:
        rows = [r for r in rows if (r.get("status") or "").lower() in selected_statuses]
    if selected_states:
        rows = [r for r in rows if (r.get("client_state") or "").upper() in selected_states]

    status_options = ["new", "reviewed", "assigned", "routed_to_triage", "closed"]
    state_options = sorted({(r.get("client_state") or "").upper() for r in _list_match_records() if r.get("client_state")})
    return render_template(
        "matches_list.html",
        matches=rows,
        status_options=status_options,
        state_options=state_options,
        selected_statuses=selected_statuses,
        selected_states=selected_states,
    )


@app.route("/matches/<intake_id>")
@_require_staff_or_admin
def match_detail(intake_id):
    row = _get_match_record(intake_id)
    if not row:
        flash("Match record not found.", "error")
        return redirect(url_for("matches_list"))

    metadata = _from_json(row["minimal_client_metadata"], {})
    ranked = _from_json(row["ranked_matches"], [])
    clinicians = _get_clinicians()
    return render_template(
        "match_detail.html",
        row=row,
        metadata=metadata,
        ranked=ranked,
        clinicians=clinicians,
        scoring_text="Scores combine Clinical Fit, Alliance Fit, Hidden Mismatch Fit, and optional Identity Fit with weighted normalization to 0-100.",
    )


@app.route("/matches/<intake_id>/rerun", methods=["POST"])
@_require_staff_or_admin
def rerun_match(intake_id):
    payload = _get_transient_screener(intake_id)
    if not payload:
        flash("Transient screener expired. Ask client to resubmit screener.", "error")
        return redirect(url_for("match_detail", intake_id=intake_id))

    client = payload["answers"]
    result = match_client_to_clinicians(client, _get_clinicians(), top_n=TOP_N)
    _save_match_record(intake_id, minimal_client_metadata(client), result["ranked"], result["status"])
    flash("Match rerun completed using active transient session data.", "success")
    return redirect(url_for("match_detail", intake_id=intake_id))


@app.route("/matches/<intake_id>/assign", methods=["POST"])
@_require_staff_or_admin
def assign_match(intake_id):
    clinician_id = request.form.get("final_assignment_clinician_id", "").strip()
    internal_note = request.form.get("internal_note", "").strip()
    if not clinician_id:
        flash("Choose a clinician to finalize assignment.", "error")
        return redirect(url_for("match_detail", intake_id=intake_id))

    _update_record_status(
        intake_id,
        status="assigned",
        final_clinician_id=clinician_id,
        notes=internal_note,
    )

    notify = request.form.get("send_notification", "none")
    notification_status = "none"
    if notify in {"clinician", "both"}:
        clinician_email = os.getenv("DEFAULT_CLINICIAN_EMAIL", "clinician-not-set@example.com")
        body = (
            f"New intake assignment finalized.\nIntake ID: {intake_id}\n"
            "Please review the intake summary in the internal system."
        )
        _log_or_send_email(clinician_email, f"New Client Assignment: {intake_id}", body)
        notification_status = "emailed_staff"

    if notify in {"client", "both"}:
        client_email = os.getenv("DEFAULT_CLIENT_EMAIL", "client-not-set@example.com")
        body = (
            f"Your intake ({intake_id}) has been reviewed.\n"
            "Next step: scheduling instructions will follow from our staff."
        )
        _log_or_send_email(client_email, f"Next Steps for Intake {intake_id}", body)
        notification_status = "both" if notification_status == "emailed_staff" else "emailed_client"

    _update_record_status(intake_id, notification_status=notification_status)
    flash("Assignment finalized.", "success")
    return redirect(url_for("match_detail", intake_id=intake_id))


@app.route("/matches/<intake_id>/route-triage", methods=["POST"])
@_require_staff_or_admin
def route_triage(intake_id):
    _update_record_status(intake_id, status="routed_to_triage")
    staff_email = os.getenv("TRIAGE_STAFF_EMAIL")
    if staff_email:
        row = _get_match_record(intake_id)
        metadata = _from_json(row["minimal_client_metadata"], {}) if row else {}
        body = (
            f"Triage Needed\nIntake ID: {intake_id}\n"
            f"Flags: {json.dumps(metadata.get('safety_routing_flags', {}), ensure_ascii=True)}\n"
            "No raw screener answers were stored."
        )
        _log_or_send_email(staff_email, f"Triage Needed: {intake_id}", body)
        _update_record_status(intake_id, notification_status="emailed_staff")

    flash("Case routed to triage.", "success")
    return redirect(url_for("match_detail", intake_id=intake_id))


@app.route("/matches/<intake_id>/close", methods=["POST"])
@_require_staff_or_admin
def close_match(intake_id):
    _update_record_status(intake_id, status="closed")
    flash("Match record closed.", "success")
    return redirect(url_for("match_detail", intake_id=intake_id))


@app.route("/api/cron/monthly-scheduler", methods=["GET"])
def cron_monthly_scheduler():
    if not _verify_cron_secret():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    month = request.args.get("month", "").strip() or _month_from_now(1)
    if not _is_preferences_locked(month):
        _lock_preferences_for_month(month)
    result = _run_guardrails_scheduler(month, publish=True, dry_run=False, triggered_by="cron")
    status_code = 200 if result.get("ok") else 500
    return jsonify(result), status_code


@app.route("/api/cron/preferences-lock", methods=["GET"])
def cron_preferences_lock():
    if not _verify_cron_secret():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    settings = _get_staff_settings()
    target_month = request.args.get("month", "").strip() or _month_from_now(1)
    deadline_local = _preference_deadline_local(target_month, settings)
    now_local = _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None))
    message_bits = []
    if not _is_preferences_locked(target_month) and now_local >= deadline_local:
        _lock_preferences_for_month(target_month)
        message_bits.append(f"Locked preferences for {target_month}.")
    elif not _is_preferences_locked(target_month):
        return jsonify({"ok": True, "message": f"Not locking yet; deadline is {deadline_local.isoformat()} local."}), 200
    else:
        message_bits.append(f"{target_month} already locked.")

    if _is_preferences_locked(target_month) and not _is_month_published(target_month):
        result = _run_guardrails_scheduler(target_month, publish=True, dry_run=False, triggered_by="cron")
        if result.get("ok"):
            message_bits.append("Auto-published schedule.")
        else:
            message_bits.append(f"Auto-publish failed: {result.get('message', 'unknown error')}")
    return jsonify({"ok": True, "message": " ".join(message_bits)}), 200


@app.route("/api/cron/pto-accrual", methods=["GET"])
def cron_pto_accrual():
    if not _verify_cron_secret():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    date_arg = request.args.get("date", "").strip()
    target_date = None
    if date_arg:
        try:
            target_date = datetime.strptime(date_arg, "%Y-%m-%d").date()
        except Exception:
            return jsonify({"ok": False, "error": "Invalid date format. Use YYYY-MM-DD."}), 400
    result = _run_pto_daily_accrual(as_of_date=target_date, triggered_by="cron")
    status_code = 200 if result.get("ok") else 500
    return jsonify(result), status_code


@app.route("/api/cron/prime-hours", methods=["GET"])
def cron_prime_hours():
    if not _verify_cron_secret():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    now_local = _utc_naive_to_local_naive(datetime.now(timezone.utc).replace(tzinfo=None))
    if now_local.day != 15:
        return jsonify({"ok": True, "message": "Skipping; this job only runs on day 15.", "date_local": now_local.date().isoformat()}), 200

    target_month = request.args.get("month", "").strip() or _month_from_now(1)
    settings = _get_staff_settings()
    if settings.get("prime_hours_last_calculated_month") == target_month:
        return jsonify({"ok": True, "message": f"Prime hours already calculated for {target_month}."}), 200

    target_location_id = settings.get("default_location_id") or None
    summary = _calculate_and_store_prime_hours(
        target_month=target_month,
        triggered_by="cron",
        location_id=target_location_id,
    )
    return jsonify({"ok": True, "message": f"Calculated prime hours for {target_month}.", "summary": summary}), 200


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5001)
