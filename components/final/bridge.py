"""SkuD MT5 command bridge. Uses only the Python standard library.

A single static bridge key (SKUD_BRIDGE_KEY) protects every endpoint; the same
key is baeked into the private PWA build, so clients never authenticate by hand.
MT5 accounts are registered over HTTPS; the bridge stores credentials in the local
SQLite database, launches portable MT5 terminals with startup.ini auto-login, and
queues orders and close requests per account. The SkuD EA inside each terminal polls locally,
claims its account's commands, and executes them in MT5.
"""

from __future__ import annotations

import hmac
import hashlib
import json
import logging
import logging.handlers
import math
import os
import re
import sqlite3
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import terminal_manager as tm

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("SKUD_DB_PATH", ROOT / "data" / "skud.sqlite3"))
LOG = logging.getLogger("skud.bridge")
BRIDGE_KEY = os.environ.get("SKUD_BRIDGE_KEY", "")
EA_TOKEN = os.environ.get("SKUD_EA_TOKEN", "")
ALLOWED_ORIGIN = os.environ.get("SKUD_ALLOWED_ORIGIN", "http://localhost:3000")
MAX_BATCH_SIZE = 100
MAX_TICK_BATCH_SIZE = 200
ORDER_TYPES = {
    "MARKET_BUY", "MARKET_SELL", "BUY_LIMIT", "SELL_LIMIT", "BUY_STOP", "SELL_STOP"
}
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._ ()-]{1,64}$")
LOGIN_RE = re.compile(r"^\d{4,20}$")
MENTOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
HEARTBEAT_STALE_SEC = 30
PROBE_FRESH_SEC = 300
CLOSE_STATUSES = {"closed", "failed"}
# Accounts below this balance cannot cover even the smallest copy trade; they
# are treated like zero-balance accounts (paused, rotation-checked) instead of
# rejecting every trade with no-money forever. Dust balances ($0.01-0.05) were
# churning through every fan-out.
MIN_BALANCE_USD = float(os.environ.get("SKUD_MIN_BALANCE_USD", "1.0"))
# Queued orders older than this are expired instead of executed: a copy trade
# filled much later is a stale trade at a price the mentor never saw. Sized to
# cover boot bring-up stagger and terminal restarts across ~80 instances.
ORDER_TTL_SECONDS = float(os.environ.get("SKUD_ORDER_TTL_SECONDS", "600"))
# Fan-out skips accounts dark longer than this (stale heartbeat, or idle time
# for never-reported accounts). Deliberately longer than the order TTL: an
# account dark 11 minutes that revives 3 minutes after the click still fills.
FANOUT_DARK_SKIP_SECONDS = float(os.environ.get("SKUD_FANOUT_DARK_SKIP_SECONDS", "1800"))
# Orders/closes claimed by an EA that then died are swept after this long.
CLAIM_TIMEOUT_SECONDS = float(os.environ.get("SKUD_CLAIM_TIMEOUT_SECONDS", "300"))
# Zero-balance resource saving: empty student terminals are paused after this
# long at zero, and paused accounts get a rotating wake-up funds check.
ZERO_BALANCE_SLEEP_AFTER = float(os.environ.get("SKUD_ZERO_BALANCE_SLEEP_AFTER", "3600"))
ZERO_BALANCE_PATROL_INTERVAL = float(os.environ.get("SKUD_ZERO_BALANCE_PATROL_INTERVAL", "600"))
# One paused account is woken for a funds check this often (one by one).
ZERO_BALANCE_CHECK_INTERVAL = float(os.environ.get("SKUD_ZERO_BALANCE_CHECK_INTERVAL", "3600"))
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_PATHS: set[str] = set()
_DEACTIVATION_LOCKS = {}
_DEACTIVATION_LOCKS_GUARD = threading.Lock()
_health_snapshot_lock = threading.Lock()
_health_snapshot: dict | None = None
_health_started_at = time.time()
_system_times_previous: tuple[int, int] | None = None
_health_running_terminals: int | None = None
_health_duplicate_managed_slots: int | None = None
_health_terminal_scan_ok: bool | None = None
_health_terminal_sampled_at: float | None = None
_health_last_process_scan = 0.0


def _deactivation_lock(login: str):
    with _DEACTIVATION_LOCKS_GUARD:
        lock = _DEACTIVATION_LOCKS.get(login)
        if lock is None:
            lock = threading.Lock()
            _DEACTIVATION_LOCKS[login] = lock
        return lock


def _initialize_db(path: Path) -> sqlite3.Connection:
    path = path or DB_PATH
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    # NORMAL sync in WAL mode: commits no longer fsync while holding the write
    # lock (checkpoints persist in the background), so one slow disk moment
    # cannot stall every other writer into "database is locked".
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            login TEXT NOT NULL,
            symbol TEXT NOT NULL,
            order_type TEXT NOT NULL,
            volume REAL NOT NULL,
            entry_price REAL NOT NULL,
            tp_enabled INTEGER NOT NULL,
            tp_distance REAL NOT NULL,
            status TEXT NOT NULL,
            ticket TEXT,
            result_message TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    order_columns = {row[1] for row in connection.execute("PRAGMA table_info(orders)")}
    if "login" not in order_columns:
        connection.execute("ALTER TABLE orders ADD COLUMN login TEXT NOT NULL DEFAULT ''")
    if "sl_enabled" not in order_columns:
        connection.execute("ALTER TABLE orders ADD COLUMN sl_enabled INTEGER NOT NULL DEFAULT 0")
    if "sl_distance" not in order_columns:
        connection.execute("ALTER TABLE orders ADD COLUMN sl_distance REAL NOT NULL DEFAULT 0")
    for name, definition in (
        ("mentor_id", "TEXT NOT NULL DEFAULT ''"),
        ("mentor_name", "TEXT NOT NULL DEFAULT ''"),
        ("source_event_id", "TEXT NOT NULL DEFAULT ''"),
        ("source_position_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in order_columns:
            connection.execute(f"ALTER TABLE orders ADD COLUMN {name} {definition}")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS batches (
            idempotency_key TEXT PRIMARY KEY,
            request_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS terminal_status (
            login TEXT PRIMARY KEY,
            connected INTEGER NOT NULL,
            trading_allowed INTEGER NOT NULL DEFAULT 0,
            ever_connected INTEGER NOT NULL DEFAULT 0,
            last_ea_connected INTEGER NOT NULL DEFAULT 0,
            last_seen REAL NOT NULL,
            message TEXT NOT NULL DEFAULT '',
            server TEXT NOT NULL DEFAULT '',
            balance REAL NOT NULL DEFAULT 0,
            balance_updated_at REAL,
            currency TEXT NOT NULL DEFAULT '',
            margin_mode TEXT NOT NULL DEFAULT ''
        )"""
    )
    status_columns = {row[1] for row in connection.execute("PRAGMA table_info(terminal_status)")}
    if "trading_allowed" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN trading_allowed INTEGER NOT NULL DEFAULT 0")
    if "ever_connected" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN ever_connected INTEGER NOT NULL DEFAULT 0")
        connection.execute("UPDATE terminal_status SET ever_connected=connected")
    if "last_ea_connected" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN last_ea_connected INTEGER NOT NULL DEFAULT 0")
        connection.execute("UPDATE terminal_status SET last_ea_connected=connected")
    if "server" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN server TEXT NOT NULL DEFAULT ''")
    if "balance" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN balance REAL NOT NULL DEFAULT 0")
    if "balance_updated_at" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN balance_updated_at REAL")
    if "currency" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN currency TEXT NOT NULL DEFAULT ''")
    if "margin_mode" not in status_columns:
        connection.execute("ALTER TABLE terminal_status ADD COLUMN margin_mode TEXT NOT NULL DEFAULT ''")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mt5_probe_balance (
            login TEXT PRIMARY KEY,
            balance REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT '',
            server TEXT NOT NULL DEFAULT '',
            checked_at REAL NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS prices (
            login TEXT NOT NULL,
            symbol TEXT NOT NULL,
            bid REAL NOT NULL,
            ask REAL NOT NULL,
            volume_min REAL NOT NULL DEFAULT 0.01,
            volume_max REAL NOT NULL DEFAULT 100,
            volume_step REAL NOT NULL DEFAULT 0.01,
            volume_limits_known INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY(login, symbol)
        )"""
    )
    price_columns = {row[1] for row in connection.execute("PRAGMA table_info(prices)")}
    for name, default in (("volume_min", "0.01"), ("volume_max", "100"), ("volume_step", "0.01"),
                          ("volume_limits_known", "0")):
        if name not in price_columns:
            connection.execute(f"ALTER TABLE prices ADD COLUMN {name} REAL NOT NULL DEFAULT {default}")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS closes (
            id TEXT PRIMARY KEY,
            login TEXT NOT NULL DEFAULT '',
            ticket TEXT NOT NULL,
            status TEXT NOT NULL,
            result_message TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    close_columns = {row[1] for row in connection.execute("PRAGMA table_info(closes)")}
    if "login" not in close_columns:
        connection.execute("ALTER TABLE closes ADD COLUMN login TEXT NOT NULL DEFAULT ''")
    if "action" not in close_columns:
        connection.execute("ALTER TABLE closes ADD COLUMN action TEXT NOT NULL DEFAULT 'close'")
    for name, definition in (
        ("mentor_id", "TEXT NOT NULL DEFAULT ''"),
        ("source_position_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in close_columns:
            connection.execute(f"ALTER TABLE closes ADD COLUMN {name} {definition}")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS positions (
            login TEXT NOT NULL,
            ticket TEXT NOT NULL,
            symbol TEXT NOT NULL,
            pos_type TEXT NOT NULL,
            volume REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY(login, ticket)
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS delivery_logs (
            event_key TEXT PRIMARY KEY,
            summarized_at REAL NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS accounts (
            login TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            server TEXT NOT NULL,
            folder_path TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    account_columns = {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}
    if "mentor_id" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN mentor_id TEXT NOT NULL DEFAULT ''")
    if "volume_multiplier" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN volume_multiplier REAL NOT NULL DEFAULT 1")
    if "max_positions" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN max_positions INTEGER NOT NULL DEFAULT 0")
    if "asleep" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN asleep INTEGER NOT NULL DEFAULT 0")
    if "role" not in account_columns:
        connection.execute("ALTER TABLE accounts ADD COLUMN role TEXT NOT NULL DEFAULT 'student'")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS mentors (
            mentor_id TEXT PRIMARY KEY,
            mentor_name TEXT NOT NULL,
            login TEXT NOT NULL,
            server TEXT NOT NULL,
            token_hash TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    mentor_columns = {row[1] for row in connection.execute("PRAGMA table_info(mentors)")}
    if "token_hash" not in mentor_columns:
        connection.execute("ALTER TABLE mentors ADD COLUMN token_hash TEXT NOT NULL DEFAULT ''")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS trade_events (
            mentor_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            position_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            login TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            volume REAL NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY(mentor_id, event_id)
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS copied_positions (
            mentor_id TEXT NOT NULL,
            source_position_id TEXT NOT NULL,
            follower_login TEXT NOT NULL,
            follower_ticket TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY(mentor_id, source_position_id, follower_login, follower_ticket)
        )"""
    )
    copied_position_info = list(connection.execute("PRAGMA table_info(copied_positions)"))
    copied_position_pk = [row[1] for row in sorted(copied_position_info, key=lambda row: row[5]) if row[5]]
    expected_copied_position_pk = ["mentor_id", "source_position_id", "follower_login", "follower_ticket"]
    if copied_position_pk != expected_copied_position_pk:
        connection.execute(
            "CREATE TABLE copied_positions_migrated ("
            "mentor_id TEXT NOT NULL,source_position_id TEXT NOT NULL,follower_login TEXT NOT NULL,"
            "follower_ticket TEXT NOT NULL,updated_at REAL NOT NULL,"
            "PRIMARY KEY(mentor_id,source_position_id,follower_login,follower_ticket))"
        )
        connection.execute(
            "INSERT OR IGNORE INTO copied_positions_migrated "
            "SELECT mentor_id,source_position_id,follower_login,follower_ticket,updated_at FROM copied_positions"
        )
        connection.execute("DROP TABLE copied_positions")
        connection.execute("ALTER TABLE copied_positions_migrated RENAME TO copied_positions")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_accounts_mentor_active ON accounts(mentor_id,is_active)"
    )
    try:
        # Two active accounts must never share a terminal folder: pausing one
        # would kill the other's terminal and their launches would fight.
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_active_folder "
            "ON accounts(folder_path) WHERE is_active=1 AND folder_path != ''"
        )
    except sqlite3.IntegrityError:
        LOG.error(
            "Shared terminal folders exist among active accounts, so the unique-slot "
            "guard could not be created. Run fix-shared-slot.py, then restart the bridge."
        )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_copied_positions_mentor_source ON copied_positions(mentor_id,source_position_id)"
    )
    return connection


def connect_db(path: Path | None = None) -> sqlite3.Connection:
    db_path = Path(path or DB_PATH)
    cache_key = str(db_path.resolve()).casefold()
    if cache_key not in _INITIALIZED_DB_PATHS:
        with _DB_INIT_LOCK:
            if cache_key not in _INITIALIZED_DB_PATHS:
                connection = _initialize_db(db_path)
                _INITIALIZED_DB_PATHS.add(cache_key)
                return connection
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


@contextmanager
def db_session():
    connection = connect_db()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def auth_matches(header: str, expected: str) -> bool:
    if not expected or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:], expected)


def client_authed(header: str) -> bool:
    return auth_matches(header, BRIDGE_KEY)


def ea_authed(header: str) -> bool:
    return auth_matches(header, BRIDGE_KEY) or auth_matches(header, EA_TOKEN)


def validate_account(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Account must be an object.")
    login = str(payload.get("login", "")).strip()
    password = str(payload.get("password", ""))
    server = str(payload.get("server", "")).strip()
    mentor_id = str(payload.get("mentor_id", "")).strip()
    role = str(payload.get("role", "student") or "student").strip().lower()
    try:
        volume_multiplier = float(payload.get("volume_multiplier", 1))
    except (TypeError, ValueError):
        raise ValueError("volume_multiplier must be a number.") from None
    if not LOGIN_RE.fullmatch(login):
        raise ValueError("login must be 4-20 digits.")
    if not 1 <= len(password) <= 128:
        raise ValueError("password must be 1-128 characters.")
    if not 1 <= len(server) <= 128:
        raise ValueError("server must be 1-128 characters.")
    if mentor_id and not MENTOR_ID_RE.fullmatch(mentor_id):
        raise ValueError("mentor_id must contain 3-64 letters, digits, underscores, or hyphens.")
    if role not in {"student", "mentor"}:
        raise ValueError("role must be student or mentor.")
    if not math.isfinite(volume_multiplier) or not 0.01 <= volume_multiplier <= 100:
        raise ValueError("volume_multiplier must be between 0.01 and 100.")
    return {
        "login": login, "password": password, "server": server, "mentor_id": mentor_id,
        "role": role, "volume_multiplier": volume_multiplier,
    }


def validate_mentor(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Mentor must be an object.")
    mentor_id = str(payload.get("mentor_id", "")).strip()
    mentor_name = str(payload.get("mentor_name", "")).strip()
    login = str(payload.get("login", "")).strip()
    server = str(payload.get("server", "")).strip()
    password = str(payload.get("password", ""))
    if not MENTOR_ID_RE.fullmatch(mentor_id):
        raise ValueError("mentor_id must contain 3-64 letters, digits, underscores, or hyphens.")
    if not 1 <= len(mentor_name) <= 80 or any(char in mentor_name for char in "|\r\n"):
        raise ValueError("mentor_name must contain 1-80 characters and cannot contain pipes.")
    if not LOGIN_RE.fullmatch(login):
        raise ValueError("login must be 4-20 digits.")
    if not 1 <= len(server) <= 128 or any(char in server for char in "|\r\n"):
        raise ValueError("server must contain 1-128 characters and cannot contain pipes.")
    if password and not 6 <= len(password) <= 128:
        raise ValueError("password must be empty or 6-128 characters.")
    return {
        "mentor_id": mentor_id, "mentor_name": mentor_name, "login": login,
        "server": server, "password": password,
    }


def validate_order(item: object) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Each order must be an object.")
    symbol = item.get("symbol")
    order_type = item.get("order_type")
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or "|" in symbol:
        raise ValueError("Symbol must contain 1-64 letters, digits, spaces, dots, underscores, parentheses, or hyphens.")
    if order_type not in ORDER_TYPES:
        raise ValueError("Unsupported order_type.")
    try:
        volume = float(item.get("volume"))
        entry_price = float(item.get("entry_price", 0))
        tp_distance = float(item.get("tp_distance", 0))
        sl_distance = float(item.get("sl_distance", 0))
    except (TypeError, ValueError):
        raise ValueError("volume, entry_price, tp_distance, and sl_distance must be numbers.") from None
    if not all(math.isfinite(value) for value in (volume, entry_price, tp_distance, sl_distance)):
        raise ValueError("volume, entry_price, tp_distance, and sl_distance must be finite numbers.")
    if not 0 < volume <= 100:
        raise ValueError("volume must be greater than 0 and no more than 100 lots.")
    market = order_type.startswith("MARKET_")
    if not market and entry_price <= 0:
        raise ValueError("Pending orders require entry_price greater than zero.")
    if market and entry_price != 0:
        raise ValueError("Market orders must use entry_price 0.")
    tp_enabled = item.get("tp_enabled", False)
    if not isinstance(tp_enabled, bool):
        raise ValueError("tp_enabled must be a boolean.")
    if tp_distance < 0 or (tp_enabled and tp_distance <= 0):
        raise ValueError("Enabled TP requires tp_distance greater than zero.")
    sl_enabled = item.get("sl_enabled", False)
    if not isinstance(sl_enabled, bool):
        raise ValueError("sl_enabled must be a boolean.")
    if sl_distance < 0 or (sl_enabled and sl_distance <= 0):
        raise ValueError("Enabled SL requires sl_distance greater than zero.")
    return {
        "symbol": symbol,
        "order_type": order_type,
        "volume": volume,
        "entry_price": entry_price,
        "tp_enabled": tp_enabled,
        "tp_distance": tp_distance,
        "sl_enabled": sl_enabled,
        "sl_distance": sl_distance,
    }


def validate_ticks(payload: object) -> tuple[str, list[dict]]:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be an object.")
    login = str(payload.get("login", "")).strip()
    if not LOGIN_RE.fullmatch(login):
        raise ValueError("login must be 4-20 digits.")
    ticks = payload.get("ticks")
    if not isinstance(ticks, list) or not 1 <= len(ticks) <= MAX_TICK_BATCH_SIZE:
        raise ValueError(f"ticks must contain 1-{MAX_TICK_BATCH_SIZE} ticks.")
    validated = []
    for tick in ticks:
        if not isinstance(tick, dict):
            raise ValueError("Each tick must be an object.")
        symbol = tick.get("symbol")
        if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or "|" in symbol:
            raise ValueError("Symbol must contain 1-64 letters, digits, spaces, dots, underscores, parentheses, or hyphens.")
        has_volume_limits = all(name in tick for name in ("volume_min", "volume_max", "volume_step"))
        try:
            bid = float(tick.get("bid"))
            ask = float(tick.get("ask"))
            volume_min = float(tick.get("volume_min", 0.01))
            volume_max = float(tick.get("volume_max", 100))
            volume_step = float(tick.get("volume_step", 0.01))
        except (TypeError, ValueError):
            raise ValueError("bid, ask, and volume limits must be numbers.") from None
        if not all(math.isfinite(value) for value in (bid, ask, volume_min, volume_max, volume_step)):
            raise ValueError("bid, ask, and volume limits must be finite numbers.")
        if bid <= 0 or ask <= 0 or volume_min <= 0 or volume_max < volume_min or volume_step <= 0:
            raise ValueError("bid/ask and volume limits must be positive and consistent.")
        validated.append({"symbol": symbol, "bid": bid, "ask": ask,
                          "volume_min": volume_min, "volume_max": volume_max, "volume_step": volume_step,
                          "volume_limits_known": has_volume_limits})
    return login, validated


def validate_positions(payload: object) -> tuple[bool, list[dict]]:
    """Validate an optional open-position snapshot; presence means replace the stored snapshot."""
    if not isinstance(payload, dict) or "positions" not in payload:
        return False, []
    raw = payload["positions"]
    if raw is None:
        raise ValueError("positions must be a list when provided.")
    if not isinstance(raw, list) or len(raw) > MAX_TICK_BATCH_SIZE:
        raise ValueError(f"positions must contain 0-{MAX_TICK_BATCH_SIZE} entries.")
    validated = []
    for position in raw:
        if not isinstance(position, dict):
            raise ValueError("Each position must be an object.")
        ticket = str(position.get("ticket", "")).strip()
        symbol = position.get("symbol")
        pos_type = str(position.get("type", "")).strip().lower()
        if not ticket.isdigit() or not 1 <= len(ticket) <= 20:
            raise ValueError("Position ticket must be numeric.")
        if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or "|" in symbol:
            raise ValueError("Position symbol is invalid.")
        if pos_type not in {"buy", "sell"}:
            raise ValueError("Position type must be buy or sell.")
        try:
            volume = float(position.get("volume"))
        except (TypeError, ValueError):
            raise ValueError("Position volume must be a number.") from None
        if not math.isfinite(volume) or volume <= 0:
            raise ValueError("Position volume must be a positive finite number.")
        validated.append({"ticket": ticket, "symbol": symbol, "type": pos_type, "volume": volume})
    return True, validated


def validate_mentor_event(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Trade event must be an object.")
    mentor_id = str(payload.get("mentor_id", "")).strip()
    mentor_name = str(payload.get("mentor_name", "")).strip()
    login = str(payload.get("login", "")).strip()
    server = str(payload.get("server", "")).strip()
    event_id = str(payload.get("event_id", "")).strip()
    position_id = str(payload.get("position_id", "")).strip()
    event_type = payload.get("event_type")
    symbol = payload.get("symbol")
    side = payload.get("side")
    if not MENTOR_ID_RE.fullmatch(mentor_id):
        raise ValueError("mentor_id must contain 3-64 letters, digits, underscores, or hyphens.")
    if not 1 <= len(mentor_name) <= 80 or any(char in mentor_name for char in "|\r\n"):
        raise ValueError("mentor_name must contain 1-80 printable characters and cannot contain pipes.")
    if not LOGIN_RE.fullmatch(login):
        raise ValueError("login must be 4-20 digits.")
    if not 1 <= len(server) <= 128 or any(char in server for char in "|\r\n"):
        raise ValueError("server must contain 1-128 characters and cannot contain pipes.")
    if not event_id.isdigit() or not 1 <= len(event_id) <= 20:
        raise ValueError("event_id must be a numeric MT5 deal ticket.")
    if not position_id.isdigit() or not 1 <= len(position_id) <= 20:
        raise ValueError("position_id must be a numeric MT5 position identifier.")
    if event_type not in {"open", "close"}:
        raise ValueError("event_type must be open or close.")
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or "|" in symbol:
        raise ValueError("Trade event symbol is invalid.")
    if side not in {"buy", "sell"}:
        raise ValueError("Trade event side must be buy or sell.")
    try:
        volume = float(payload.get("volume"))
    except (TypeError, ValueError):
        raise ValueError("Trade event volume must be a number.") from None
    if not math.isfinite(volume) or volume <= 0 or volume > 100:
        raise ValueError("Trade event volume must be greater than zero and no more than 100 lots.")
    tp_enabled = payload.get("tp_enabled", False)
    if not isinstance(tp_enabled, bool):
        raise ValueError("tp_enabled must be a boolean.")
    try:
        tp_distance = float(payload.get("tp_distance", 0))
    except (TypeError, ValueError):
        raise ValueError("tp_distance must be a number.") from None
    if not math.isfinite(tp_distance) or tp_distance < 0 or (tp_enabled and tp_distance <= 0):
        raise ValueError("tp_distance must be a non-negative number and positive when tp_enabled is true.")
    sl_enabled = payload.get("sl_enabled", False)
    if not isinstance(sl_enabled, bool):
        raise ValueError("sl_enabled must be a boolean.")
    try:
        sl_distance = float(payload.get("sl_distance", 0))
    except (TypeError, ValueError):
        raise ValueError("sl_distance must be a number.") from None
    if not math.isfinite(sl_distance) or sl_distance < 0 or (sl_enabled and sl_distance <= 0):
        raise ValueError("sl_distance must be a non-negative number and positive when sl_enabled is true.")
    result = {
        "mentor_id": mentor_id,
        "mentor_name": mentor_name,
        "login": login,
        "server": server,
        "event_id": event_id,
        "position_id": position_id,
        "event_type": event_type,
        "symbol": symbol,
        "side": side,
        "volume": volume,
    }
    if "tp_enabled" in payload or "tp_distance" in payload:
        result["tp_enabled"] = tp_enabled
        result["tp_distance"] = tp_distance
    if "sl_enabled" in payload or "sl_distance" in payload:
        result["sl_enabled"] = sl_enabled
        result["sl_distance"] = sl_distance
    return result


def _snap_volume(scaled: float, volume_min: float, volume_max: float, volume_step: float) -> float:
    """Snap to a volume MT5 will accept: a multiple of volume_step inside
    [volume_min, volume_max]. Floors so a client never gets more than they
    asked for; only the minimum can push a volume up."""
    if volume_step > 0:
        snapped = math.floor(scaled / volume_step + 1e-9) * volume_step
        if snapped < volume_min:
            snapped = math.ceil(volume_min / volume_step - 1e-9) * volume_step
        scaled = snapped
    return min(max(scaled, volume_min), volume_max)


def scale_follower_volume(db: sqlite3.Connection, follower: sqlite3.Row, symbol: str, event_volume: float) -> float:
    """Scale a mentor trade by the follower's volume_multiplier and snap it to
    the broker volume limits that follower's terminal last reported. Until the
    terminal has reported verified limits for this symbol, the mentor's own
    volume is passed through unchanged — it was accepted by the same broker,
    so it can never be rejected as an invalid lot size."""
    scaled = event_volume * follower["volume_multiplier"]
    limits = db.execute(
        "SELECT volume_min,volume_max,volume_step,volume_limits_known FROM prices WHERE login=? AND symbol=?",
        (follower["login"], symbol),
    ).fetchone()
    if limits and limits["volume_limits_known"]:
        scaled = _snap_volume(scaled, limits["volume_min"], limits["volume_max"], limits["volume_step"])
    else:
        scaled = event_volume
    return round(scaled, 8)


def _boot_order() -> str:
    """Terminal bring-up order: oldest accounts first by default; the batch
    script's -Reverse switch sets SKUD_BOOT_ORDER=desc for newest first."""
    return "DESC" if os.environ.get("SKUD_BOOT_ORDER", "").strip().lower() == "desc" else "ASC"


def mark_terminal_restarting(login: str, message: str) -> None:
    """Clear the connected flag until this terminal sends a new heartbeat."""
    with db_session() as db:
        db.execute(
            "UPDATE terminal_status SET connected=0,trading_allowed=0,message=? WHERE login=?",
            (message, login),
        )


def reset_terminal_statuses_on_boot() -> None:
    """Require fresh heartbeats after bridge startup without changing last_seen."""
    with db_session() as db:
        db.execute(
            "UPDATE terminal_status SET connected=0,trading_allowed=0,"
            "message='Bridge restarted; waiting for a fresh EA heartbeat.'"
        )


_deferred_student_launches = threading.Event()

# Auto-recovery backoff for terminals that exit without sending a fresh EA
# heartbeat. Repeated failures increase the delay, capped at one hour.
# Configurable via SKUD_LAUNCH_BACKOFF_SEC (default 10 minutes).
LAUNCH_BACKOFF_SEC = float(os.environ.get("SKUD_LAUNCH_BACKOFF_SEC", "600") or "600")
MAX_LAUNCH_BACKOFF_SEC = 3600.0
_recent_auto_launches: dict[str, float] = {}
_auto_launch_failures: dict[str, int] = {}
REQUIRE_MENTOR_READY = os.environ.get("SKUD_REQUIRE_MENTOR_READY", "0").strip().lower() in {"1", "true", "yes"}


def _mentor_readiness_error(account: dict | sqlite3.Row, running: set[str] | None = None,
                            now: float | None = None) -> str | None:
    # Mentor-first boot order is always kept, but blocking student launches on
    # mentor heartbeat freshness is opt-in: a dead mentor slot must never
    # lock the rest of the copy fleet out of trading.
    if not REQUIRE_MENTOR_READY:
        return None
    if str(account["role"] or "student") != "student":
        return None
    mentor_id = str(account["mentor_id"] or "")
    if not mentor_id:
        return "SkuD Turbo has not assigned a source account to this student yet."

    with db_session() as db:
        mentor = db.execute(
            "SELECT m.login,m.server,m.is_active,a.is_active AS account_active,"
            "a.server AS account_server,ts.connected,ts.last_seen,ts.server AS reported_server,"
            "ts.balance_updated_at "
            "FROM mentors m "
            "LEFT JOIN accounts a ON a.login=m.login AND a.mentor_id=m.mentor_id AND a.role='mentor' "
            "LEFT JOIN terminal_status ts ON ts.login=m.login "
            "WHERE m.mentor_id=?",
            (mentor_id,),
        ).fetchone()
    if not mentor or not mentor["is_active"] or not mentor["account_active"]:
        return "SkuD Turbo's source account is not active on the bridge."

    if running is None:
        try:
            running = tm.running_logins(ttl=0)
        except RuntimeError as error:
            return f"Could not verify the mentor terminal process: {error}"
    if mentor["login"] not in running:
        return "SkuD Turbo's source terminal is not running."

    now = time.time() if now is None else now
    heartbeat_age = now - mentor["last_seen"] if mentor["last_seen"] is not None else None
    if (not mentor["connected"] or heartbeat_age is None
            or heartbeat_age < 0 or heartbeat_age >= HEARTBEAT_STALE_SEC):
        return "SkuD Turbo is waiting for a fresh EA heartbeat from its source terminal."
    if mentor["account_server"] != mentor["server"] or mentor["reported_server"] != mentor["server"]:
        return "SkuD Turbo's source terminal has not confirmed the configured broker server."
    balance_age = (
        now - mentor["balance_updated_at"]
        if mentor["balance_updated_at"] is not None else None
    )
    if balance_age is None or balance_age < 0 or balance_age >= HEARTBEAT_STALE_SEC:
        return "SkuD Turbo's source terminal has not reported a fresh balance."
    return None


def _ensure_account_terminal(account: dict | sqlite3.Row,
                             running: set[str] | None = None) -> tuple[bool, str]:
    readiness_error = _mentor_readiness_error(account, running=running)
    if readiness_error:
        if str(account["role"] or "student") == "student":
            _deferred_student_launches.set()
        return False, f"Student terminal launch blocked: {readiness_error}"
    return tm.ensure_terminal(dict(account))


def _ensure_account_terminal_in_background(account: dict | sqlite3.Row) -> None:
    launched, message = _ensure_account_terminal(account)
    if not launched:
        LOG.warning("Terminal launch for login %s was not started: %s", account["login"], message)


def reconcile_missing_terminals() -> dict:
    """Launch active accounts whose managed MT5 terminal is not currently running."""
    running = tm.running_logins(ttl=0)
    with db_session() as db:
        rows = db.execute(
            "SELECT a.*,ts.connected AS heartbeat_connected,ts.last_seen AS heartbeat_last_seen,"
            "ts.server AS heartbeat_server FROM accounts a "
            "LEFT JOIN terminal_status ts ON ts.login=a.login "
            "WHERE a.is_active=1 AND a.asleep=0 "
            f"ORDER BY CASE WHEN role='mentor' THEN 0 ELSE 1 END, created_at {_boot_order()}"
        ).fetchall()
    results = []
    now = time.time()
    for row in rows:
        login = row["login"]
        if login in running:
            heartbeat_age = (
                now - row["heartbeat_last_seen"]
                if row["heartbeat_last_seen"] is not None else None
            )
            heartbeat_fresh = (
                row["heartbeat_connected"]
                and row["heartbeat_server"] == row["server"]
                and heartbeat_age is not None
                and 0 <= heartbeat_age < HEARTBEAT_STALE_SEC
            )
            if heartbeat_fresh:
                _recent_auto_launches.pop(login, None)
                _auto_launch_failures.pop(login, None)
            results.append({"login": login, "status": "already_running"})
            continue
        readiness_error = _mentor_readiness_error(row, running=running)
        if readiness_error:
            results.append({
                "login": login,
                "status": "deferred",
                "message": f"Student terminal launch blocked: {readiness_error}",
            })
            continue
        last_attempt = _recent_auto_launches.get(login, 0.0)
        failures = _auto_launch_failures.get(login, 0)
        backoff = min(
            max(0.0, LAUNCH_BACKOFF_SEC) * (2 ** min(failures, 10)),
            MAX_LAUNCH_BACKOFF_SEC,
        )
        if last_attempt and now - last_attempt < backoff:
            retry_in = int(backoff - (now - last_attempt))
            results.append({
                "login": login,
                "status": "backoff",
                "message": f"Terminal exited after its last auto-launch; retrying in {retry_in}s.",
            })
            continue
        if last_attempt:
            failures += 1
            _auto_launch_failures[login] = failures
            LOG.warning(
                "Auto-recovery retry %d for login %s after no fresh EA heartbeat; "
                "the next retry delay increases up to %d minutes.",
                failures,
                login,
                int(MAX_LAUNCH_BACKOFF_SEC // 60),
            )
        ok, message = _ensure_account_terminal(row, running=running)
        _recent_auto_launches[login] = now
        if not ok:
            status = "failed"
        elif "already running" in message:
            status = "already_running"
        elif "in progress" in message:
            status = "in_progress"
        else:
            status = "launch_requested"
        results.append({"login": login, "status": status, "message": message})
    result = {
        "active_accounts": len(rows),
        "already_running": sum(result["status"] == "already_running" for result in results),
        "launch_requested": sum(result["status"] == "launch_requested" for result in results),
        "in_progress": sum(result["status"] == "in_progress" for result in results),
        "deferred": sum(result["status"] == "deferred" for result in results),
        "failed": sum(result["status"] == "failed" for result in results),
        "results": results,
    }
    if result["deferred"]:
        _deferred_student_launches.set()
    else:
        _deferred_student_launches.clear()
    return result


def launch_missing_batch(limit: int) -> dict:
    """Launch up to `limit` active accounts whose terminal is not running.

    Same shape as reconcile_missing_terminals, plus `remaining`: active accounts
    left for a later batch. Used by SKUD_BOOT_BATCH_SIZE bring-up so the operator
    can review each batch before pressing on.
    """
    running = tm.running_logins(ttl=0)
    with db_session() as db:
        rows = db.execute(
            "SELECT * FROM accounts WHERE is_active=1 AND asleep=0 "
            f"ORDER BY CASE WHEN role='mentor' THEN 0 ELSE 1 END, created_at {_boot_order()}"
        ).fetchall()
    results = []
    remaining = 0
    deferred = 0
    budget = max(1, int(limit))
    for row in rows:
        login = row["login"]
        if login in running:
            results.append({"login": login, "status": "already_running"})
            continue
        readiness_error = _mentor_readiness_error(row, running=running)
        if readiness_error:
            deferred += 1
            remaining += 1
            results.append({
                "login": login,
                "status": "deferred",
                "message": f"Student terminal launch blocked: {readiness_error}",
            })
            continue
        if budget <= 0:
            remaining += 1
            results.append({"login": login, "status": "pending_batch"})
            continue
        budget -= 1
        ok, message = _ensure_account_terminal(row, running=running)
        if not ok:
            status = "failed"
        elif "already running" in message:
            status = "already_running"
        elif "in progress" in message:
            status = "in_progress"
        else:
            status = "launch_requested"
        results.append({"login": login, "status": status, "message": message})
    return {
        "active_accounts": len(rows),
        "already_running": sum(result["status"] == "already_running" for result in results),
        "launch_requested": sum(result["status"] == "launch_requested" for result in results),
        "in_progress": sum(result["status"] == "in_progress" for result in results),
        "deferred": deferred,
        "failed": sum(result["status"] == "failed" for result in results),
        "remaining": remaining,
        "results": results,
    }


def reconcile_on_boot(force_refresh: bool = False) -> None:
    """Launch active accounts, optionally closing and refreshing managed terminals first."""
    if force_refresh:
        try:
            running = tm.running_logins(ttl=0)
        except RuntimeError as error:
            LOG.error("Terminal refresh skipped because running terminals could not be enumerated: %s", error)
            _boot_launches_complete.set()
            return
        LOG.warning("Refreshing eligible managed MT5 terminals before recovery")
        with db_session() as db:
            accounts = db.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
        for account in accounts:
            login = account["login"]
            if login not in running:
                continue
            if account["role"] == "student":
                readiness_error = _mentor_readiness_error(account, running=running)
                if readiness_error:
                    LOG.warning(
                        "Preserving running student terminal %s during refresh: %s",
                        login,
                        readiness_error,
                    )
                    continue
            tm.stop_account_terminal(account["folder_path"])
    try:
        result = reconcile_missing_terminals()
    except RuntimeError as error:
        LOG.error("Terminal recovery skipped because running terminals could not be enumerated: %s", error)
        _boot_launches_complete.set()
        return
    for account in result["results"]:
        if account["status"] == "failed":
            LOG.error("Terminal recovery failed for login %s: %s", account["login"], account["message"])
    LOG.info(
        "Terminal recovery complete: %d active, %d already running, %d launch requested, %d in progress, "
        "%d deferred until SkuD Turbo is ready, %d failed",
        result["active_accounts"],
        result["already_running"],
        result["launch_requested"],
        result["in_progress"],
        result["deferred"],
        result["failed"],
    )
    _boot_launches_complete.set()


def start_reconciliation_in_background(force_refresh: bool = False) -> threading.Thread:
    """Reconcile accounts without delaying the bridge from accepting requests."""
    worker = threading.Thread(
        target=reconcile_on_boot,
        kwargs={"force_refresh": force_refresh},
        name="skud-terminal-reconciliation",
        daemon=True,
    )
    worker.start()
    return worker


def _deferred_student_launch_loop() -> None:
    while True:
        if not _deferred_student_launches.wait(timeout=60):
            continue
        # Clear before waiting so a still-unready mentor produces a calm
        # one-minute recovery pass instead of a 15-second relaunch storm.
        _deferred_student_launches.clear()
        time.sleep(60)
        try:
            result = reconcile_missing_terminals()
        except RuntimeError as error:
            LOG.warning("Deferred student terminal recovery could not enumerate running terminals: %s", error)
            continue
        if result["launch_requested"]:
            LOG.info(
                "Deferred recovery launched %d student terminal(s); %d still waiting for SkuD Turbo.",
                result["launch_requested"],
                result["deferred"],
            )


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "SkuDBridge/2.2"

    def log_message(self, fmt: str, *args: object) -> None:
        message = fmt % args
        if os.environ.get("SKUD_HTTP_ACCESS_LOG", "").strip().lower() in {"1", "true", "yes"}:
            LOG.info("%s - %s", self.client_address[0], message)
            return
        status_match = re.search(r'"\s(\d{3})\s', message) or re.match(r"code\s+(\d{3})", message)
        if status_match and int(status_match.group(1)) >= 400:
            LOG.warning("%s - %s", self.client_address[0], message)

    def _send(self, status: int, payload: object = None, content_type: str = "application/json") -> None:
        if payload is None:
            body = b""
        elif content_type == "text/plain; charset=utf-8":
            body = str(payload).encode("utf-8")
        else:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            origin = self.headers.get("Origin")
            if origin and origin == ALLOWED_ORIGIN:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The client (EA, Caddy, or a browser) hung up before the response
            # was written. The request itself was already processed.
            self.close_connection = True

    def _read_json(self) -> object:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 256_000:
            raise ValueError("Request body must be between 1 byte and 256 KB.")
        return json.loads(self.rfile.read(length))

    def _provision_mentor_terminal(self, mentor: dict, now: float) -> str | None:
        """Upsert the mentor's own MT5 account row and launch its terminal.

        Mirrors the /v1/accounts upsert: reuse the existing slot when the login is
        already registered, otherwise claim a free slot. Returns the terminal
        result message ("launched", warnings, or "failed: ..."), or None when no
        slot could be assigned.
        """
        with db_session() as db:
            existing = db.execute("SELECT * FROM accounts WHERE login=?", (mentor["login"],)).fetchone()
        if existing:
            folder_path = existing["folder_path"]
            with db_session() as db:
                slot_recycled = not existing["is_active"] and db.execute(
                    "SELECT 1 FROM accounts WHERE folder_path=? AND is_active=1 AND login<>?",
                    (folder_path, mentor["login"]),
                ).fetchone() is not None
            if slot_recycled:
                # The old slot now belongs to another active account; claim a
                # free one rather than stopping or sharing that terminal.
                with db_session() as db:
                    used = {
                        row[0] for row in db.execute(
                            "SELECT folder_path FROM accounts WHERE is_active=1 "
                            "AND folder_path IS NOT NULL AND folder_path != ''"
                        )
                    }
                try:
                    folder_path = str(tm.assign_slot(used))
                except RuntimeError:
                    return None
            else:
                # Re-provisioning always restarts the terminal so a wedged EA
                # gets a fresh process even when credentials are unchanged.
                try:
                    tm.stop_account_terminal(existing["folder_path"])
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    raise RuntimeError(
                        f"Could not stop the previous MT5 terminal before updating credentials: {error}"
                    ) from error
            with db_session() as db:
                db.execute(
                    "UPDATE accounts SET password=?,server=?,folder_path=?,mentor_id=?,role='mentor',is_active=1,updated_at=? "
                    "WHERE login=?",
                    (mentor["password"], mentor["server"], folder_path, mentor["mentor_id"], now, mentor["login"]),
                )
        else:
            with db_session() as db:
                used = {
                    row[0] for row in db.execute(
                        "SELECT folder_path FROM accounts WHERE is_active=1 AND folder_path IS NOT NULL AND folder_path != ''"
                    )
                }
                try:
                    slot = tm.assign_slot(used)
                except RuntimeError:
                    return None
                folder_path = str(slot)
                db.execute(
                    "INSERT INTO accounts(login,password,server,folder_path,mentor_id,role,is_active,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,'mentor',1,?,?)",
                    (mentor["login"], mentor["password"], mentor["server"], folder_path,
                     mentor["mentor_id"], now, now),
                )
        mark_terminal_restarting(
            mentor["login"], "Mentor terminal restarted; waiting for a fresh EA heartbeat."
        )
        try:
            launched, message = tm.ensure_terminal({
                "login": mentor["login"],
                "password": mentor["password"],
                "server": mentor["server"],
                "folder_path": folder_path,
                "role": "mentor",
                "mentor_meta": {"mentor_id": mentor["mentor_id"], "mentor_name": mentor["mentor_name"]},
            })
        except Exception as exc:
            return f"failed: {str(exc)[:200]}"
        return message if launched else f"failed: {message}"

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Idempotency-Key")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/client":
            body = (ROOT / "client.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/health":
            return self._send(200, {"status": "ok", "service": "SkuD MT5 bridge"})
        if parsed.path == "/v1/metrics":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            with _health_snapshot_lock:
                snapshot = _health_snapshot
            if snapshot is None:
                return self._send(503, {"error": "Health metrics are warming up."})
            return self._send(200, snapshot)
        if parsed.path == "/v1/status":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = parse_qs(parsed.query).get("login", [""])[0].strip()
            now = time.time()
            with db_session() as db:
                if login:
                    account = db.execute(
                        "SELECT server,is_active,asleep,role,mentor_id FROM accounts WHERE login=?", (login,)
                    ).fetchone()
                    if not account:
                        return self._send(404, {"error": "Unknown MT5 student account."})
                    row = db.execute(
                        "SELECT connected,trading_allowed,ever_connected,last_ea_connected,last_seen,message,server,balance,"
                        "balance_updated_at,currency,margin_mode "
                        "FROM terminal_status WHERE login=?", (login,)
                    ).fetchone()
                    probe = db.execute(
                        "SELECT balance,currency,server,checked_at FROM mt5_probe_balance WHERE login=?",
                        (login,),
                    ).fetchone()
                    server_matches = bool(row and row["server"] == account["server"])
                    heartbeat_fresh = bool(row and now - row["last_seen"] < HEARTBEAT_STALE_SEC)
                    connected = bool(row and row["connected"] and server_matches and heartbeat_fresh)
                    last_ea_connected = bool(row and row["last_ea_connected"] and server_matches)
                    probe_fresh = bool(
                        probe
                        and 0 <= now - probe["checked_at"] < PROBE_FRESH_SEC
                        and probe["server"].casefold() == account["server"].casefold()
                    )
                    mt5_login_confirmed = connected or probe_fresh
                    margin_mode = row["margin_mode"] if row else ""
                    mode_known = margin_mode in {"hedging", "netting", "exchange"}
                    trading_allowed = (
                        bool(row["trading_allowed"])
                        if row and mode_known
                        else connected if row else False
                    )
                    copying_ready = (
                        connected and trading_allowed and margin_mode == "hedging"
                        if mode_known else None
                    )
                    if account["asleep"]:
                        state = "sleeping"
                        message = "Paused: zero balance. It restarts automatically when funds arrive."
                    elif row and row["connected"] and not server_matches:
                        state = "server_mismatch"
                        message = f"MT5 reports server {row['server'] or 'unknown'}; expected {account['server']}."
                    elif connected and not mode_known:
                        state = "mode_unknown"
                        message = "MT5 is connected, but this terminal does not report account mode, so copy-trading compatibility cannot be verified."
                    elif connected and margin_mode != "hedging":
                        state = "mode_unsupported"
                        message = f"MT5 is connected, but this account uses {margin_mode} mode. SkuD copy trading currently requires a hedging account."
                    elif connected and not trading_allowed:
                        state = "trading_disabled"
                        message = row["message"] or "MT5 is connected, but trading is not allowed for this account."
                    elif connected:
                        state = "connected"
                        message = row["message"] or f"MT5 login confirmed on {row['server']}."
                    elif probe_fresh:
                        state = "copier_delayed"
                        message = (
                            "MT5 login was confirmed by a read-only check, but the SkuD copier "
                            "heartbeat is delayed. Copying is not confirmed."
                        )
                    elif last_ea_connected:
                        state = "heartbeat_delayed"
                        message = (
                            "The last EA update confirmed MT5 connected, but no newer heartbeat "
                            "has arrived. Showing the last known connection and balance."
                        )
                    elif row and row["ever_connected"]:
                        state = "disconnected"
                        message = "MT5 was connected before but is now disconnected. Check the terminal's broker connection."
                    elif row and heartbeat_fresh:
                        state = "login_unverified"
                        message = "MT5 has not confirmed this broker login. Check the MT5 login, trading password, and exact server name."
                    elif row:
                        state = "login_unverified"
                        message = "No recent MT5 login confirmation. Check the MT5 login, trading password, and exact server name."
                    else:
                        state = "starting"
                        message = "Waiting for MT5 to confirm the broker login. If this continues, verify the login, trading password, and server."
                    if (
                        account["role"] == "student"
                        and account["is_active"]
                        and not account["asleep"]
                        and not connected
                    ):
                        running = tm.cached_running_logins()
                        if running is not None and login not in running:
                            readiness_error = _mentor_readiness_error(account, running=running, now=now)
                            if readiness_error:
                                state = "waiting_for_mentor"
                                message = f"Waiting for SkuD Turbo: {readiness_error}"
                    use_probe_balance = bool(
                        probe_fresh
                        and (
                            not row
                            or row["balance_updated_at"] is None
                            or probe["checked_at"] > row["balance_updated_at"]
                        )
                    )
                    balance = (
                        float(probe["balance"])
                        if use_probe_balance
                        else float(row["balance"])
                        if row and (
                            row["balance_updated_at"] is not None or row["currency"]
                        )
                        else None
                    )
                    balance_updated_at = (
                        probe["checked_at"]
                        if use_probe_balance
                        else row["balance_updated_at"]
                        if row
                        else None
                    )
                    currency = (
                        probe["currency"]
                        if use_probe_balance
                        else row["currency"]
                        if row
                        else ""
                    )
                    balance_source = "mt5_probe" if use_probe_balance else "ea" if balance is not None else None
                    issue = db.execute(
                        "SELECT status,COALESCE(result_message,'') AS result_message,created_at FROM orders "
                        "WHERE login=? AND status IN ('rejected','failed') AND created_at>? "
                        "ORDER BY created_at DESC LIMIT 1",
                        (login, now - 86400),
                    ).fetchone()
                    return self._send(200, {
                        "login": login,
                        "terminal_connected": connected,
                        "last_ea_connected": last_ea_connected,
                        "mt5_login_confirmed": mt5_login_confirmed,
                        "trading_allowed": trading_allowed,
                        "copying_ready": copying_ready,
                        "margin_mode": margin_mode,
                        "state": state,
                        "last_trade_issue": dict(issue) if issue else None,
                        "expected_server": account["server"],
                        "reported_server": row["server"] if row else "",
                        "last_seen": row["last_seen"] if row else None,
                        "balance_updated_at": balance_updated_at,
                        "balance_source": balance_source,
                        "message": message,
                        "balance": balance,
                        "currency": currency,
                    })
                count = db.execute("SELECT COUNT(*) AS c FROM accounts WHERE is_active=1").fetchone()["c"]
            return self._send(200, {"status": "ok", "service": "SkuD MT5 bridge", "active_accounts": count})
        if parsed.path == "/v1/accounts":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            fresh_process_scan = parse_qs(parsed.query).get("fresh", [""])[0] == "1"
            running = tm.running_logins(ttl=0 if fresh_process_scan else 10)
            now = time.time()
            with db_session() as db:
                rows = db.execute(
                    "SELECT a.*,ts.connected AS heartbeat_connected,"
                    "ts.trading_allowed AS heartbeat_trading_allowed,"
                    "ts.ever_connected AS heartbeat_ever_connected,"
                    "ts.last_seen AS heartbeat_last_seen,ts.message AS heartbeat_message,"
                    "ts.server AS heartbeat_server,ts.balance AS heartbeat_balance,"
                    "ts.balance_updated_at AS heartbeat_balance_updated_at,"
                    "ts.currency AS heartbeat_currency,ts.margin_mode AS heartbeat_margin_mode,"
                    "p.balance AS probe_balance,p.currency AS probe_currency,"
                    "p.server AS probe_server,p.checked_at AS probe_checked_at "
                    "FROM accounts a LEFT JOIN terminal_status ts ON ts.login=a.login "
                    "LEFT JOIN mt5_probe_balance p ON p.login=a.login "
                    "ORDER BY a.created_at"
                ).fetchall()
                accounts = []
                for row in rows:
                    heartbeat_fresh = (
                        row["heartbeat_last_seen"] is not None
                        and now - row["heartbeat_last_seen"] < HEARTBEAT_STALE_SEC
                    )
                    has_heartbeat = row["heartbeat_last_seen"] is not None
                    reported_server = row["heartbeat_server"] or ""
                    margin_mode = row["heartbeat_margin_mode"] or ""
                    mode_known = margin_mode in {"hedging", "netting", "exchange"}
                    terminal_running = row["login"] in running
                    probe_age = (
                        now - row["probe_checked_at"]
                        if row["probe_checked_at"] is not None else None
                    )
                    probe_fresh = bool(
                        row["is_active"]
                        and not row["asleep"]
                        and probe_age is not None
                        and 0 <= probe_age < PROBE_FRESH_SEC
                        and (row["probe_server"] or "").casefold() == row["server"].casefold()
                    )
                    connected = bool(
                        row["heartbeat_connected"]
                        and heartbeat_fresh
                        and reported_server == row["server"]
                    )
                    if not row["is_active"]:
                        state = "inactive"
                        message = "This MT5 account is inactive."
                    elif row["asleep"]:
                        state = "sleeping"
                        message = "Paused: zero balance. The terminal restarts automatically when funds arrive."
                    elif has_heartbeat and heartbeat_fresh and reported_server != row["server"]:
                        state = "server_mismatch"
                        message = (
                            f"MT5 reports server {reported_server or 'unknown'}; "
                            f"expected {row['server']}."
                        )
                    elif connected and not mode_known:
                        state = "mode_unknown"
                        message = (
                            "MT5 is connected, but account mode is not reported, "
                            "so copy-trading compatibility cannot be verified."
                        )
                    elif connected and margin_mode != "hedging":
                        state = "mode_unsupported"
                        message = f"This account uses {margin_mode} mode; copy trading requires hedging mode."
                    elif connected and not row["heartbeat_trading_allowed"]:
                        state = "trading_disabled"
                        message = "MT5 is connected, but trading is not allowed for this account."
                    elif connected:
                        state = "connected"
                        message = row["heartbeat_message"] or "MT5 login confirmed."
                    elif probe_fresh:
                        state = "copier_delayed"
                        message = (
                            "MT5 login and balance were confirmed by the read-only checker, "
                            "but the SkuD copier heartbeat is missing. Copying is not confirmed."
                        )
                    elif row["heartbeat_ever_connected"]:
                        state = "disconnected"
                        message = "MT5 was connected before but has no recent broker connection."
                    elif has_heartbeat:
                        state = "login_unverified"
                        message = (
                            row["heartbeat_message"]
                            if heartbeat_fresh and row["heartbeat_message"]
                            else "MT5 has not confirmed this broker login. Check the login, password, and server."
                        )
                    else:
                        state = "starting"
                        message = "Waiting for MT5 to confirm the broker login."
                    if (
                        row["is_active"]
                        and not row["asleep"]
                        and not terminal_running
                        and not probe_fresh
                        and row["role"] == "student"
                    ):
                        state = "terminal_not_running"
                        message = (
                            "MT5 terminal is not running. The read-only checker cannot verify the broker login "
                            "until the terminal starts."
                        )
                    if (
                        row["role"] == "student"
                        and row["is_active"]
                        and not row["asleep"]
                        and not terminal_running
                    ):
                        readiness_error = _mentor_readiness_error(row, running=running, now=now)
                        if readiness_error:
                            state = "waiting_for_mentor"
                            message = f"Waiting for SkuD Turbo: {readiness_error}"
                    trading_allowed = (
                        bool(row["heartbeat_trading_allowed"])
                        if mode_known and has_heartbeat
                        else None
                    )
                    copying_ready = (
                        connected and trading_allowed and margin_mode == "hedging"
                        if mode_known else None
                    )
                    use_probe_balance = bool(
                        probe_fresh
                        and (
                            row["heartbeat_balance_updated_at"] is None
                            or row["probe_checked_at"] > row["heartbeat_balance_updated_at"]
                        )
                    )
                    balance = (
                        float(row["probe_balance"])
                        if use_probe_balance
                        else float(row["heartbeat_balance"])
                        if row["heartbeat_balance_updated_at"] is not None
                        or row["heartbeat_currency"]
                        else None
                    )
                    balance_updated_at = (
                        row["probe_checked_at"]
                        if use_probe_balance
                        else row["heartbeat_balance_updated_at"]
                    )
                    currency = (
                        row["probe_currency"]
                        if use_probe_balance
                        else row["heartbeat_currency"] or ""
                    )
                    accounts.append({
                        "login": row["login"],
                        "server": row["server"],
                        "folder_path": row["folder_path"],
                        "is_active": bool(row["is_active"]),
                        "mentor_id": row["mentor_id"],
                        "volume_multiplier": row["volume_multiplier"],
                        "max_positions": row["max_positions"],
                        "asleep": bool(row["asleep"]),
                        "role": row["role"],
                        "terminal_running": terminal_running,
                        "ea_connected": connected,
                        "mt5_login_confirmed": connected or probe_fresh,
                        "probe_confirmed": probe_fresh,
                        "probe_checked_at": row["probe_checked_at"] if probe_fresh else None,
                        "state": state,
                        "trading_allowed": trading_allowed,
                        "copying_ready": copying_ready,
                        "margin_mode": margin_mode,
                        "reported_server": reported_server,
                        "last_seen": row["heartbeat_last_seen"],
                        "balance": balance,
                        "balance_updated_at": balance_updated_at,
                        "balance_source": "mt5_probe" if use_probe_balance else "ea" if balance is not None else None,
                        "currency": currency,
                        "message": message,
                    })
            return self._send(200, {"accounts": accounts})
        if parsed.path == "/v1/mentors":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            with db_session() as db:
                rows = db.execute(
                    "SELECT m.mentor_id,m.mentor_name,m.login,m.server,m.is_active,m.created_at,m.updated_at,"
                    "COUNT(a.login) AS active_followers "
                    "FROM mentors m LEFT JOIN accounts a "
                    "ON a.mentor_id=m.mentor_id AND a.is_active=1 "
                    "GROUP BY m.mentor_id ORDER BY m.created_at"
                ).fetchall()
                mentors = [
                    {**dict(row), "is_active": bool(row["is_active"])}
                    for row in rows
                ]
            return self._send(200, {"mentors": mentors})
        match = re.fullmatch(r"/v1/mentors/([A-Za-z0-9_-]{3,64})", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            mentor_id = match.group(1)
            with db_session() as db:
                mentor = db.execute(
                    "SELECT mentor_id,mentor_name,login,server,is_active,created_at,updated_at "
                    "FROM mentors WHERE mentor_id=?",
                    (mentor_id,),
                ).fetchone()
                if not mentor:
                    return self._send(404, {"error": "Unknown mentor."})
                followers = db.execute(
                    "SELECT a.login,a.server,a.is_active,a.volume_multiplier,a.role,"
                    "ts.connected,ts.last_seen,ts.balance,ts.currency "
                    "FROM accounts a LEFT JOIN terminal_status ts ON ts.login=a.login "
                    "WHERE a.mentor_id=? ORDER BY a.created_at",
                    (mentor_id,),
                ).fetchall()
                events = db.execute(
                    "SELECT event_id,position_id,event_type,login,symbol,side,volume,created_at "
                    "FROM trade_events WHERE mentor_id=? ORDER BY created_at DESC LIMIT 50",
                    (mentor_id,),
                ).fetchall()
            return self._send(200, {
                "mentor": {**dict(mentor), "is_active": bool(mentor["is_active"])},
                "followers": [
                    {**dict(row), "is_active": bool(row["is_active"]),
                     "connected": bool(row["connected"] if row["connected"] is not None else 0)}
                    for row in followers
                ],
                "events": [dict(row) for row in events],
            })
        if parsed.path == "/v1/prices":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            params = parse_qs(parsed.query)
            login = params.get("login", [""])[0].strip()
            symbols_param = params.get("symbols", [""])[0]
            clauses = []
            arguments: list = []
            if login:
                if not LOGIN_RE.fullmatch(login):
                    return self._send(400, {"error": "login must be 4-20 digits."})
                clauses.append("login=?")
                arguments.append(login)
            else:
                clauses.append("login IN (SELECT login FROM accounts WHERE is_active=1)")
            if symbols_param.strip():
                symbols = [symbol.strip() for symbol in symbols_param.split(",") if symbol.strip()]
                if not symbols or any(not SYMBOL_RE.fullmatch(symbol) or "|" in symbol for symbol in symbols):
                    return self._send(400, {"error": "Invalid symbols filter."})
                clauses.append("symbol IN (%s)" % ",".join("?" * len(symbols)))
                arguments.extend(symbols)
            now = time.time()
            with db_session() as db:
                rows = db.execute(
                    "SELECT login,symbol,bid,ask,volume_min,volume_max,volume_step,volume_limits_known,updated_at FROM prices WHERE " + " AND ".join(clauses),
                    arguments,
                ).fetchall()
            prices = [
                {
                    "login": row["login"],
                    "symbol": row["symbol"],
                    "bid": row["bid"],
                    "ask": row["ask"],
                    "volume_min": row["volume_min"],
                    "volume_max": row["volume_max"],
                    "volume_step": row["volume_step"],
                    "volume_limits_known": bool(row["volume_limits_known"]),
                    "age_sec": round(now - row["updated_at"], 1),
                }
                for row in rows
            ]
            return self._send(200, {"prices": prices, "now": now})
        if parsed.path == "/v1/logs":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            params = parse_qs(parsed.query)
            file_key = params.get("file", ["current"])[0].strip() or "current"
            if file_key != "current" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", file_key):
                return self._send(400, {"error": "file must be 'current' or a YYYY-MM-DD date."})
            contains = params.get("contains", [""])[0].strip()[:200]
            try:
                line_count = int(params.get("lines", ["300"])[0])
            except ValueError:
                line_count = 300
            line_count = max(1, min(line_count, 1000))
            files = _log_files()
            result = _tail_log(file_key, contains, line_count)
            if result is None:
                return self._send(404, {"error": "No such log file.", "files": files})
            tail, truncated = result
            return self._send(200, {
                "file": file_key,
                "files": files,
                "lines": tail,
                "truncated": truncated,
            })
        if parsed.path == "/v1/trade-log":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            params = parse_qs(parsed.query)
            login = params.get("login", [""])[0].strip()
            try:
                limit = int(params.get("limit", ["10"])[0])
            except ValueError:
                limit = 10
            limit = max(1, min(limit, 200))
            with db_session() as db:
                if login:
                    if not LOGIN_RE.fullmatch(login):
                        return self._send(400, {"error": "login must be 4-20 digits."})
                    rows = db.execute(
                        "SELECT symbol,order_type,volume,status,ticket,"
                        "COALESCE(result_message,'') AS result_message,created_at,source_position_id "
                        "FROM orders WHERE login=? AND mentor_id!='' "
                        "ORDER BY created_at DESC LIMIT ?",
                        (login, limit),
                    ).fetchall()
                    terminal = db.execute(
                        "SELECT connected,last_seen,balance,currency,margin_mode "
                        "FROM terminal_status WHERE login=?",
                        (login,),
                    ).fetchone()
                    return self._send(200, {
                        "login": login,
                        "orders": [dict(row) for row in rows],
                        "terminal": dict(terminal) if terminal else None,
                    })
                trades = db.execute(
                    "SELECT mentor_id,source_position_id,symbol,order_type,volume,"
                    "MIN(created_at) AS created_at FROM orders "
                    "WHERE mentor_id!='' AND source_position_id!='' "
                    "GROUP BY mentor_id,source_position_id ORDER BY created_at DESC LIMIT ?",
                    (min(limit, 25),),
                ).fetchall()
                result = []
                for trade in trades:
                    rows = db.execute(
                        "SELECT login,status,ticket,COALESCE(result_message,'') AS result_message "
                        "FROM orders WHERE mentor_id=? AND source_position_id=? "
                        "ORDER BY status,login",
                        (trade["mentor_id"], trade["source_position_id"]),
                    ).fetchall()
                    counts: dict[str, int] = {}
                    for row in rows:
                        counts[row["status"]] = counts.get(row["status"], 0) + 1
                    result.append({
                        "source_position_id": trade["source_position_id"],
                        "symbol": trade["symbol"],
                        "order_type": trade["order_type"],
                        "volume": trade["volume"],
                        "created_at": trade["created_at"],
                        "counts": counts,
                        "accounts": [dict(row) for row in rows],
                    })
                return self._send(200, {"trades": result})
        match = re.fullmatch(r"/v1/orders/([0-9a-f-]+)", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            with db_session() as db:
                row = db.execute(
                    "SELECT id,status,ticket,result_message,created_at,updated_at FROM orders WHERE id=?",
                    (match.group(1),),
                ).fetchone()
            if not row:
                return self._send(404, {"error": "Unknown order."})
            return self._send(200, dict(row))
        if parsed.path == "/v1/commands/next":
            if not ea_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = parse_qs(parsed.query).get("login", [""])[0].strip()
            now = time.time()
            with db_session() as db:
                account = db.execute(
                    "SELECT a.is_active,a.max_positions,ts.margin_mode FROM accounts a "
                    "LEFT JOIN terminal_status ts ON ts.login=a.login WHERE a.login=?",
                    (login,),
                ).fetchone()
                if not account:
                    return self._send(403, {"error": "EA login is not a registered SkuD account."})
                if not account["is_active"]:
                    return self._send(403, {"error": "MT5 account is deactivated."})
                db.execute("BEGIN IMMEDIATE")
                if account and account["margin_mode"] in {"netting", "exchange"}:
                    message = (
                        f"Copy trading requires a hedging account; this account uses "
                        f"{account['margin_mode']} mode."
                    )
                    db.execute(
                        "UPDATE orders SET status='failed',result_message=?,updated_at=? "
                        "WHERE login=? AND status='queued' AND mentor_id!=''",
                        (message, now, login),
                    )
                db.execute(
                    "UPDATE orders SET status='failed',result_message=?,updated_at=? "
                    "WHERE login=? AND status='queued' AND created_at<?",
                    (
                        f"Order expired: it waited more than {ORDER_TTL_SECONDS:.0f}s for the terminal, "
                        "so it was not executed as a stale trade.",
                        now, login, now - ORDER_TTL_SECONDS,
                    ),
                )
                db.execute(
                    "UPDATE orders SET status='failed',result_message=?,updated_at=? "
                    "WHERE login=? AND status='claimed' AND updated_at<?",
                    (
                        "Terminal stopped before reporting a result; not retried to avoid a duplicate trade.",
                        now, login, now - CLAIM_TIMEOUT_SECONDS,
                    ),
                )
                max_positions = int(account["max_positions"] or 0)
                if max_positions > 0:
                    open_positions = db.execute(
                        "SELECT COUNT(*) AS c FROM positions WHERE login=?", (login,)
                    ).fetchone()["c"]
                    if open_positions >= max_positions:
                        # The client set a cap on open trades: skip new copies
                        # rather than executing them late once a slot frees up.
                        db.execute(
                            "UPDATE orders SET status='failed',result_message=?,updated_at=? "
                            "WHERE login=? AND status='queued'",
                            (
                                f"Risk limit: this account allows at most {max_positions} open trades.",
                                now, login,
                            ),
                        )
                        db.commit()
                        return self._send(204)
                row = db.execute(
                    "SELECT * FROM orders WHERE status='queued' AND login=? ORDER BY created_at LIMIT 1", (login,)
                ).fetchone()
                if not row:
                    db.commit()
                    return self._send(204)
                db.execute("UPDATE orders SET status='claimed',updated_at=? WHERE id=? AND status='queued'", (now, row["id"]))
                db.commit()
            fields = [
                row["id"], row["symbol"], row["order_type"], f'{row["volume"]:.8f}',
                f'{row["entry_price"]:.10f}', "1" if row["tp_enabled"] else "0",
                f'{row["tp_distance"]:.10f}', "1" if row["sl_enabled"] else "0",
                f'{row["sl_distance"]:.10f}', row["mentor_name"],
            ]
            return self._send(200, "|".join(fields), "text/plain; charset=utf-8")
        if parsed.path == "/v1/closes/next":
            if not ea_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = parse_qs(parsed.query).get("login", [""])[0].strip()
            now = time.time()
            with db_session() as db:
                account = db.execute("SELECT is_active FROM accounts WHERE login=?", (login,)).fetchone()
                if not account:
                    return self._send(403, {"error": "EA login is not a registered SkuD account."})
                if not account["is_active"]:
                    return self._send(403, {"error": "MT5 account is deactivated."})
                db.execute("BEGIN IMMEDIATE")
                # A close claimed by an EA that then died must go back in the
                # queue: re-closing an already-closed ticket fails harmlessly,
                # but a close that is never retried leaves the position open.
                db.execute(
                    "UPDATE closes SET status='queued',updated_at=? "
                    "WHERE login=? AND status='claimed' AND updated_at<?",
                    (now, login, now - CLAIM_TIMEOUT_SECONDS),
                )
                row = db.execute(
                    "SELECT * FROM closes WHERE status='queued' AND login=? ORDER BY created_at LIMIT 1", (login,)
                ).fetchone()
                if not row:
                    db.commit()
                    return self._send(204)
                db.execute("UPDATE closes SET status='claimed',updated_at=? WHERE id=? AND status='queued'", (now, row["id"]))
                db.commit()
            return self._send(200, row["id"] + "|" + row["ticket"] + "|" + row["action"], "text/plain; charset=utf-8")
        if parsed.path == "/v1/positions":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = parse_qs(parsed.query).get("login", [""])[0].strip()
            if not LOGIN_RE.fullmatch(login):
                return self._send(400, {"error": "login must be 4-20 digits."})
            with db_session() as db:
                rows = db.execute(
                    "SELECT ticket,symbol,pos_type,volume,updated_at FROM positions WHERE login=?", (login,)
                ).fetchall()
            return self._send(200, {"positions": [dict(row) for row in rows]})
        match = re.fullmatch(r"/v1/closes/([0-9a-f-]+)", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            with db_session() as db:
                row = db.execute(
                    "SELECT id,status,ticket,result_message,created_at,updated_at FROM closes WHERE id=?",
                    (match.group(1),),
                ).fetchone()
            if not row:
                return self._send(404, {"error": "Unknown close request."})
            return self._send(200, dict(row))
        return self._send(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/v1/terminals/restart-dark":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            if not _trigger_restart_dark():
                return self._send(200, {"status": "already_running"})
            LOG.info("Restart-dark pass started by operator.")
            return self._send(202, {"status": "started"})
        if parsed.path == "/v1/terminals/reconcile":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                result = reconcile_missing_terminals()
            except RuntimeError as error:
                LOG.error("Manual terminal recovery could not safely enumerate running terminals: %s", error)
                return self._send(503, {"error": str(error)})
            return self._send(200, result)
        if parsed.path == "/v1/mentors":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                mentor = validate_mentor(self._read_json())
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            now = time.time()
            with db_session() as db:
                conflict = db.execute(
                    "SELECT mentor_id FROM mentors WHERE login=? AND server=? AND mentor_id!=?",
                    (mentor["login"], mentor["server"], mentor["mentor_id"]),
                ).fetchone()
                if conflict:
                    return self._send(409, {"error": "This MT5 login/server is already registered to another mentor."})
                db.execute(
                    "INSERT INTO mentors(mentor_id,mentor_name,login,server,token_hash,is_active,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,1,?,?) ON CONFLICT(mentor_id) DO UPDATE SET "
                    "mentor_name=excluded.mentor_name,login=excluded.login,server=excluded.server,"
                    "token_hash=excluded.token_hash,is_active=1,updated_at=excluded.updated_at",
                    (mentor["mentor_id"], mentor["mentor_name"], mentor["login"], mentor["server"], "", now, now),
                )
            response = {
                "mentor_id": mentor["mentor_id"], "mentor_name": mentor["mentor_name"],
            }
            if mentor["password"]:
                try:
                    terminal_message = self._provision_mentor_terminal(mentor, now)
                except RuntimeError as error:
                    return self._send(503, {"error": str(error)})
                if terminal_message is None:
                    return self._send(503, {"error": "No terminal slot available for the mentor account."})
                response["terminal"] = terminal_message
            return self._send(200, response)
        if parsed.path == "/v1/mentor/events":
            authorization = self.headers.get("Authorization", "")
            if not auth_matches(authorization, BRIDGE_KEY):
                return self._send(401, {"error": "Unauthorized"})
            try:
                event = validate_mentor_event(self._read_json())
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            now = time.time()
            with db_session() as db:
                db.execute("BEGIN IMMEDIATE")
                mentor = db.execute(
                    "SELECT mentor_name,login,server,is_active FROM mentors WHERE mentor_id=?",
                    (event["mentor_id"],),
                ).fetchone()
                # A bridge-key event may register the one configured platform mentor.
                supplied_is_bridge_key = auth_matches(authorization, BRIDGE_KEY)
                if not mentor and supplied_is_bridge_key:
                    db.execute(
                        "INSERT INTO mentors(mentor_id,mentor_name,login,server,token_hash,is_active,created_at,updated_at) "
                        "VALUES(?,?,?,?,'',1,?,?)",
                        (event["mentor_id"], event["mentor_name"], event["login"], event["server"], now, now),
                    )
                    mentor = db.execute(
                        "SELECT mentor_name,login,server,is_active FROM mentors WHERE mentor_id=?",
                        (event["mentor_id"],),
                    ).fetchone()
                if not mentor or not mentor["is_active"]:
                    return self._send(403, {"error": "Mentor is not registered or is inactive."})
                if (mentor["login"], mentor["server"]) != (event["login"], event["server"]):
                    return self._send(403, {"error": "Trade event account does not match the registered mentor."})
                if event["mentor_name"] != mentor["mentor_name"]:
                    return self._send(403, {"error": "Trade event name does not match the registered mentor."})
                existing = db.execute(
                    "SELECT 1 FROM trade_events WHERE mentor_id=? AND event_id=?",
                    (event["mentor_id"], event["event_id"]),
                ).fetchone()
                if existing:
                    return self._send(200, {"event_id": event["event_id"], "duplicate": True, "queued": 0})
                db.execute(
                    "INSERT INTO trade_events(mentor_id,event_id,position_id,event_type,login,symbol,side,volume,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (event["mentor_id"], event["event_id"], event["position_id"], event["event_type"],
                     event["login"], event["symbol"], event["side"], event["volume"], now),
                )
                queued = 0
                skipped_unsupported_mode = 0
                skipped_unavailable_symbol = 0
                skipped_dark = 0
                skipped_unauthorized = 0
                if event["event_type"] == "open":
                    followers = db.execute(
                        "SELECT a.login,a.volume_multiplier,a.updated_at,ts.margin_mode,ts.last_seen,"
                        "ts.connected,ts.ever_connected FROM accounts a "
                        "LEFT JOIN terminal_status ts ON ts.login=a.login "
                        "WHERE a.mentor_id=? AND a.is_active=1 AND a.asleep=0 AND a.login!=?",
                        (event["mentor_id"], event["login"]),
                    ).fetchall()
                    for follower in followers:
                        if follower["margin_mode"] in {"netting", "exchange"}:
                            skipped_unsupported_mode += 1
                            continue
                        # An account dark far beyond the order TTL is skipped
                        # instead of queueing a near-certain expiry. The skip
                        # threshold is deliberately longer than the TTL so an
                        # account that revives shortly after the click can
                        # still fill its queued order.
                        last_seen = follower["last_seen"]
                        if last_seen is not None:
                            is_dark = now - last_seen >= FANOUT_DARK_SKIP_SECONDS
                        else:
                            is_dark = now - (follower["updated_at"] or 0) >= FANOUT_DARK_SKIP_SECONDS
                        if is_dark:
                            skipped_dark += 1
                            continue
                        # An account whose EA checks in but has never once been
                        # authorized by the broker (wrong login or server) can
                        # never fill — skip it until a real broker connection
                        # flips ever_connected, exactly like a dark account.
                        if (follower["connected"] is not None
                                and not follower["connected"]
                                and not follower["ever_connected"]):
                            skipped_unauthorized += 1
                            continue
                        # A live account that reports prices but not this symbol
                        # can never fill the order — fail it fast with a readable
                        # reason instead of a broker round-trip rejection.
                        live_prices = db.execute(
                            "SELECT 1 FROM prices WHERE login=? AND updated_at>? LIMIT 1",
                            (follower["login"], now - 3600),
                        ).fetchone()
                        if live_prices and not db.execute(
                            "SELECT 1 FROM prices WHERE login=? AND symbol=? LIMIT 1",
                            (follower["login"], event["symbol"]),
                        ).fetchone():
                            skipped_unavailable_symbol += 1
                            db.execute(
                                "INSERT INTO orders(id,login,symbol,order_type,volume,entry_price,tp_enabled,tp_distance,"
                                "sl_enabled,sl_distance,status,result_message,mentor_id,mentor_name,source_event_id,source_position_id,created_at,updated_at) "
                                "VALUES(?,?,?,?,?,0,?,?,?,?,'failed',?,?,?,?,?,?,?)",
                                (str(uuid4()), follower["login"], event["symbol"],
                                 "MARKET_BUY" if event["side"] == "buy" else "MARKET_SELL", event["volume"],
                                 int(event.get("tp_enabled", False)), float(event.get("tp_distance", 0)),
                                 int(event.get("sl_enabled", False)), float(event.get("sl_distance", 0)),
                                 f"Symbol {event['symbol']} is not available on this account.",
                                 event["mentor_id"], mentor["mentor_name"], event["event_id"], event["position_id"], now, now),
                            )
                            continue
                        volume = scale_follower_volume(db, follower, event["symbol"], event["volume"])
                        db.execute(
                            "INSERT INTO orders(id,login,symbol,order_type,volume,entry_price,tp_enabled,tp_distance,"
                            "sl_enabled,sl_distance,status,mentor_id,mentor_name,source_event_id,source_position_id,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,0,?,?,?,?,'queued',?,?,?,?,?,?)",
                            (str(uuid4()), follower["login"], event["symbol"],
                             "MARKET_BUY" if event["side"] == "buy" else "MARKET_SELL", volume,
                             int(event.get("tp_enabled", False)), float(event.get("tp_distance", 0)),
                             int(event.get("sl_enabled", False)), float(event.get("sl_distance", 0)),
                             event["mentor_id"], mentor["mentor_name"], event["event_id"], event["position_id"], now, now),
                        )
                        queued += 1
                    connected = sum(
                        1 for follower in followers
                        if follower["last_seen"] is not None
                        and now - follower["last_seen"] < HEARTBEAT_STALE_SEC
                        and follower["margin_mode"] not in {"netting", "exchange"}
                    )
                    LOG.info(
                        "Mentor %s opened %s %s %.2f (position %s): queued for %d followers, "
                        "%d currently connected%s%s.",
                        mentor["mentor_name"], event["side"], event["symbol"], event["volume"],
                        event["position_id"], queued, connected,
                        f", {skipped_dark} dark skipped" if skipped_dark else "",
                        f", {skipped_unauthorized} unauthorized skipped" if skipped_unauthorized else "",
                        f", {skipped_unavailable_symbol} symbol skipped" if skipped_unavailable_symbol else "",
                    )
                else:
                    copied = db.execute(
                        "SELECT follower_login,follower_ticket FROM copied_positions "
                        "WHERE mentor_id=? AND source_position_id=?",
                        (event["mentor_id"], event["position_id"]),
                    ).fetchall()
                    for position in copied:
                        db.execute(
                            "INSERT INTO closes(id,login,ticket,action,status,mentor_id,source_position_id,created_at,updated_at) "
                            "VALUES(?,?,?,'close','queued',?,?,?,?)",
                            (str(uuid4()), position["follower_login"], position["follower_ticket"],
                             event["mentor_id"], event["position_id"], now, now),
                        )
                        queued += 1
                    db.execute(
                        "DELETE FROM copied_positions WHERE mentor_id=? AND source_position_id=?",
                        (event["mentor_id"], event["position_id"]),
                    )
            return self._send(202, {
                "event_id": event["event_id"],
                "duplicate": False,
                "queued": queued,
                "skipped_unsupported_mode": skipped_unsupported_mode if event["event_type"] == "open" else 0,
                "skipped_unavailable_symbol": skipped_unavailable_symbol if event["event_type"] == "open" else 0,
                "skipped_dark": skipped_dark if event["event_type"] == "open" else 0,
                "skipped_unauthorized": skipped_unauthorized if event["event_type"] == "open" else 0,
            })
        if parsed.path == "/v1/accounts":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Account must be an object.")
                role_provided = bool(str(payload.get("role", "")).strip())
                account = validate_account(payload)
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            now = time.time()
            with db_session() as db:
                existing = db.execute("SELECT * FROM accounts WHERE login=?", (account["login"],)).fetchone()
            effective_role = account["role"]
            effective_mentor_id = account["mentor_id"]
            if existing:
                if not role_provided:
                    effective_role = existing["role"]
                if not effective_mentor_id:
                    effective_mentor_id = existing["mentor_id"]
            launch_account = {
                **account,
                "role": effective_role,
                "mentor_id": effective_mentor_id,
            }
            readiness_error = _mentor_readiness_error(launch_account)
            if readiness_error and existing:
                return self._send(503, {
                    "error": f"Student terminal launch blocked: {readiness_error}",
                })
            if existing:
                folder_path = existing["folder_path"]
                with db_session() as db:
                    slot_recycled = not existing["is_active"] and db.execute(
                        "SELECT 1 FROM accounts WHERE folder_path=? AND is_active=1 AND login<>?",
                        (folder_path, account["login"]),
                    ).fetchone() is not None
                if slot_recycled:
                    # The old slot was handed to another active account while this
                    # one was disconnected: claim a free slot instead of sharing a
                    # terminal, and leave the other account's terminal running.
                    with db_session() as db:
                        used = {
                            row[0] for row in db.execute(
                                "SELECT folder_path FROM accounts WHERE is_active=1 "
                                "AND folder_path IS NOT NULL AND folder_path != ''"
                            )
                        }
                    try:
                        folder_path = str(tm.assign_slot(used))
                    except RuntimeError as error:
                        return self._send(503, {"error": str(error)})
                else:
                    # A reconnect always restarts the terminal: an EA wedged
                    # with unchanged credentials must still get a fresh process.
                    try:
                        tm.stop_account_terminal(existing["folder_path"])
                    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                        return self._send(503, {"error": f"Could not stop the previous MT5 terminal before updating credentials: {error}"})
                # role keeps the existing value unless the request sets it explicitly,
                # so re-provisioning a mentor's login as a plain account never demotes it.
                role_value = account["role"] if role_provided else ""
                with db_session() as db:
                    db.execute(
                        "UPDATE accounts SET password=?,server=?,folder_path=?,mentor_id=CASE WHEN ?='' THEN mentor_id ELSE ? END,"
                        "role=CASE WHEN ?='' THEN role ELSE ? END,volume_multiplier=?,"
                        "is_active=1,asleep=0,updated_at=? WHERE login=?",
                        (account["password"], account["server"], folder_path, account["mentor_id"], account["mentor_id"],
                         role_value, role_value, account["volume_multiplier"], now, account["login"]),
                    )
            else:
                with db_session() as db:
                    used = {
                        row[0] for row in db.execute(
                            "SELECT folder_path FROM accounts WHERE is_active=1 AND folder_path IS NOT NULL AND folder_path != ''"
                        )
                    }
                    try:
                        slot = tm.assign_slot(used)
                    except RuntimeError as error:
                        return self._send(503, {"error": str(error)})
                    folder_path = str(slot)
                    db.execute(
                        "INSERT INTO accounts(login,password,server,folder_path,mentor_id,role,volume_multiplier,is_active,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,1,?,?)",
                        (account["login"], account["password"], account["server"], folder_path,
                         account["mentor_id"], account["role"], account["volume_multiplier"], now, now),
                    )
            mark_terminal_restarting(
                account["login"], "MT5 terminal restarted; waiting for a fresh EA heartbeat."
            )
            launch_account = {
                "login": account["login"],
                "password": account["password"],
                "server": account["server"],
                "folder_path": folder_path,
                "role": effective_role,
                "mentor_id": effective_mentor_id,
            }
            # Role defaults to "student" when the request omits it, but the stored
            # role may be "mentor" (the CASE-WHEN above keeps it). Launch with the
            # stored role so a mentor account always gets the Mentor EA/chart.
            with db_session() as db:
                stored = db.execute(
                    "SELECT role,mentor_id FROM accounts WHERE login=?", (account["login"],)
                ).fetchone()
            if stored:
                launch_account["role"] = stored["role"] or account["role"]
                if stored["mentor_id"]:
                    with db_session() as db:
                        mentor_row = db.execute(
                            "SELECT mentor_id,mentor_name FROM mentors WHERE mentor_id=?",
                            (stored["mentor_id"],),
                        ).fetchone()
                    if mentor_row:
                        launch_account["mentor_meta"] = {
                            "mentor_id": mentor_row["mentor_id"],
                            "mentor_name": mentor_row["mentor_name"],
                        }
            launched, message = _ensure_account_terminal(launch_account)
            if not launched and message.startswith("Student terminal launch blocked:") and not existing:
                _deferred_student_launches.set()
                return self._send(200, {
                    "login": account["login"],
                    "folder_path": folder_path,
                    "launched": False,
                    "deferred": True,
                    "message": message,
                })
            return self._send(200 if launched else 503, {
                "login": account["login"],
                "folder_path": folder_path,
                "launched": launched,
                "message": message,
            })
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/launch", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            with db_session() as db:
                account = db.execute("SELECT * FROM accounts WHERE login=?", (login,)).fetchone()
            if not account:
                return self._send(404, {"error": "Unknown account."})
            if not account["is_active"]:
                return self._send(409, {"error": "Account is deactivated. Reconnect it from the app first."})
            ok, message = _launch_and_verify(account)
            if ok and account["asleep"]:
                # An explicit launch is the operator waking this account.
                with db_session() as db:
                    db.execute("UPDATE accounts SET asleep=0,updated_at=? WHERE login=?", (time.time(), login))
                _check_failures.pop(login, None)
                _next_check_at.pop(login, None)
                LOG.info("Login %s woken by operator launch — back in the copy fleet.", login)
            return self._send(200 if ok else 503, {"login": login, "launched": ok, "message": message})
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/restart", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            with db_session() as db:
                account = db.execute("SELECT * FROM accounts WHERE login=?", (login,)).fetchone()
            if not account:
                return self._send(404, {"error": "Unknown account."})
            if not account["is_active"]:
                return self._send(409, {"error": "Account is deactivated. Reconnect it from the app first."})
            readiness_error = _mentor_readiness_error(account)
            if readiness_error:
                _deferred_student_launches.set()
                return self._send(503, {
                    "error": f"Student terminal restart blocked: {readiness_error}",
                })
            try:
                tm.stop_account_terminal(account["folder_path"])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return self._send(503, {"error": f"Could not stop the MT5 terminal before restarting: {error}"})
            mark_terminal_restarting(login, "MT5 restarting; waiting for a fresh EA heartbeat.")
            ok, message = _launch_and_verify(account)
            if ok:
                with db_session() as db:
                    db.execute("UPDATE accounts SET asleep=0,updated_at=? WHERE login=?", (time.time(), login))
                _check_failures.pop(login, None)
                _next_check_at.pop(login, None)
                LOG.info(
                    "Login %s restarted by operator — terminal process survived launch check; "
                    "waiting for a fresh EA heartbeat.",
                    login,
                )
            return self._send(200 if ok else 503, {"login": login, "launched": ok, "message": message})
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/deactivate", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            with _deactivation_lock(login):
                with db_session() as db:
                    account = db.execute(
                        "SELECT folder_path,is_active FROM accounts WHERE login=?", (login,)
                    ).fetchone()
                if not account:
                    return self._send(404, {"error": "Unknown account."})
                if not account["is_active"]:
                    return self._send(200, {
                        "status": "deactivated",
                        "login": login,
                        "terminal_stopped": False,
                        "already_deactivated": True,
                    })
                try:
                    tm.stop_account_terminal(account["folder_path"])
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    return self._send(503, {"error": f"Could not stop this account's MT5 terminal: {error}"})
                tm.clear_account_charts(account["folder_path"])
                with db_session() as db:
                    db.execute(
                        "UPDATE accounts SET is_active=0,updated_at=? WHERE login=?",
                        (time.time(), login),
                    )
                LOG.info("Login %s deactivated by the client — terminal stopped, excluded from the copy fleet.",
                         login)
                return self._send(200, {"status": "deactivated", "login": login, "terminal_stopped": True})
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/pause", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            with db_session() as db:
                account = db.execute("SELECT folder_path FROM accounts WHERE login=?", (login,)).fetchone()
            if not account:
                return self._send(404, {"error": "Unknown account."})
            try:
                tm.stop_account_terminal(account["folder_path"])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return self._send(503, {"error": f"Could not stop this account's MT5 terminal: {error}"})
            with db_session() as db:
                db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login=?", (time.time(), login))
            LOG.info("Login %s paused by the operator — terminal stopped, skipped by bring-ups; "
                     "the funds rotation re-checks it automatically.", login)
            return self._send(200, {"login": login, "paused": True})
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/risk", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Risk settings must be an object.")
                multiplier = payload.get("volume_multiplier")
                max_positions = payload.get("max_positions")
                if multiplier is not None:
                    multiplier = float(multiplier)
                    if not math.isfinite(multiplier) or not 0.01 <= multiplier <= 100:
                        raise ValueError("volume_multiplier must be between 0.01 and 100.")
                if max_positions is not None:
                    max_positions = int(max_positions)
                    if not 0 <= max_positions <= 50:
                        raise ValueError("max_positions must be between 0 (unlimited) and 50.")
                if multiplier is None and max_positions is None:
                    raise ValueError("Provide volume_multiplier and/or max_positions.")
            except (json.JSONDecodeError, ValueError, TypeError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                account = db.execute(
                    "SELECT volume_multiplier,max_positions FROM accounts WHERE login=?", (login,)
                ).fetchone()
                if not account:
                    return self._send(404, {"error": "Unknown account."})
                # Partial updates keep whichever setting the caller did not send.
                if multiplier is None:
                    multiplier = account["volume_multiplier"]
                if max_positions is None:
                    max_positions = account["max_positions"]
                db.execute(
                    "UPDATE accounts SET volume_multiplier=?,max_positions=?,updated_at=? WHERE login=?",
                    (multiplier, max_positions, time.time(), login),
                )
            return self._send(200, {
                "login": login,
                "volume_multiplier": multiplier,
                "max_positions": max_positions,
            })
        match = re.fullmatch(r"/v1/accounts/(\d{4,20})/mentor", parsed.path)
        if match:
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            login = match.group(1)
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be an object.")
                mentor_id = str(payload.get("mentor_id", "")).strip()
                if mentor_id and not MENTOR_ID_RE.fullmatch(mentor_id):
                    raise ValueError("mentor_id must contain 3-64 letters, digits, underscores, or hyphens.")
                multiplier = None
                if payload.get("volume_multiplier") is not None:
                    try:
                        multiplier = float(payload.get("volume_multiplier"))
                    except (TypeError, ValueError):
                        raise ValueError("volume_multiplier must be a number.") from None
                    if not math.isfinite(multiplier) or not 0.01 <= multiplier <= 100:
                        raise ValueError("volume_multiplier must be between 0.01 and 100.")
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                account = db.execute("SELECT login FROM accounts WHERE login=?", (login,)).fetchone()
                if not account:
                    return self._send(404, {"error": "Unknown account."})
                if mentor_id and not db.execute(
                    "SELECT 1 FROM mentors WHERE mentor_id=?", (mentor_id,)
                ).fetchone():
                    return self._send(404, {"error": "Unknown mentor."})
                if multiplier is not None:
                    db.execute(
                        "UPDATE accounts SET mentor_id=?,volume_multiplier=?,updated_at=? WHERE login=?",
                        (mentor_id, multiplier, time.time(), login),
                    )
                else:
                    db.execute(
                        "UPDATE accounts SET mentor_id=?,updated_at=? WHERE login=?",
                        (mentor_id, time.time(), login),
                    )
            return self._send(200, {
                "login": login, "mentor_id": mentor_id, "volume_multiplier": multiplier,
            })
        if parsed.path == "/v1/orders":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be an object.")
                login = str(payload.get("login", "")).strip()
                orders = payload.get("orders")
                if not LOGIN_RE.fullmatch(login):
                    raise ValueError("Provide a numeric MT5 login for the orders.")
                if not isinstance(orders, list) or not 1 <= len(orders) <= MAX_BATCH_SIZE:
                    raise ValueError(f"orders must contain 1-{MAX_BATCH_SIZE} orders.")
                validated = [validate_order(order) for order in orders]
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                account = db.execute(
                    "SELECT * FROM accounts WHERE login=? AND is_active=1", (login,)
                ).fetchone()
                if not account:
                    return self._send(409, {"error": "Unknown or inactive MT5 account."})
            idempotency_key = self.headers.get("Idempotency-Key", "")
            if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
                return self._send(400, {"error": "Provide an Idempotency-Key (8-128 safe characters)."})
            request_hash = hashlib.sha256(
                json.dumps({"login": login, "orders": validated}, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            now = time.time()
            created = [{"id": str(uuid4()), "status": "queued"} for _ in validated]
            response_body = {"orders": created, "count": len(created), "replayed": False}
            with db_session() as db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute(
                    "SELECT request_hash,response_json FROM batches WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if previous:
                    db.commit()
                    if previous["request_hash"] != request_hash:
                        return self._send(409, {"error": "Idempotency-Key was already used for a different order batch."})
                    cached = json.loads(previous["response_json"])
                    cached["replayed"] = True
                    return self._send(200, cached)
                db.executemany(
                    "INSERT INTO orders(id,login,symbol,order_type,volume,entry_price,tp_enabled,tp_distance,sl_enabled,sl_distance,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?)",
                    [
                        (record["id"], login, order["symbol"], order["order_type"], order["volume"],
                         order["entry_price"], int(order["tp_enabled"]), order["tp_distance"],
                         int(order["sl_enabled"]), order["sl_distance"], now, now)
                        for record, order in zip(created, validated)
                    ],
                )
                db.execute(
                    "INSERT INTO batches(idempotency_key,request_hash,response_json,created_at) VALUES(?,?,?,?)",
                    (idempotency_key, request_hash, json.dumps(response_body), now),
                )
            if login not in tm.running_logins():
                threading.Thread(
                    target=_ensure_account_terminal_in_background,
                    args=(dict(account),),
                    daemon=True,
                ).start()
            return self._send(202, response_body)
        if parsed.path == "/v1/positions/close":
            if not client_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be an object.")
                login = str(payload.get("login", "")).strip()
                if not LOGIN_RE.fullmatch(login):
                    raise ValueError("Provide a numeric MT5 login for the close request.")
                tickets = payload.get("tickets")
                action = str(payload.get("action", "close")).strip().lower()
                if action not in {"close", "cancel"}:
                    raise ValueError("action must be close or cancel.")
                if tickets == "all":
                    normalized = ["0"]
                elif isinstance(tickets, list) and 1 <= len(tickets) <= MAX_BATCH_SIZE:
                    normalized = []
                    for ticket in tickets:
                        text = str(ticket).strip()
                        if not text.isdigit() or not 1 <= len(text) <= 20:
                            raise ValueError("Each ticket must be a numeric position ticket.")
                        normalized.append(text)
                else:
                    raise ValueError(f"tickets must be 'all' or a list of 1-{MAX_BATCH_SIZE} numeric tickets.")
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                account = db.execute(
                    "SELECT * FROM accounts WHERE login=? AND is_active=1", (login,)
                ).fetchone()
                if not account:
                    return self._send(409, {"error": "Unknown or inactive MT5 account."})
                now = time.time()
                created = [{"id": str(uuid4()), "status": "queued"} for _ in normalized]
                db.executemany(
                    "INSERT INTO closes(id,login,ticket,action,status,created_at,updated_at) VALUES(?,?,?,?,'queued',?,?)",
                    [(record["id"], login, ticket, action, now, now) for record, ticket in zip(created, normalized)],
                )
            if login not in tm.running_logins():
                threading.Thread(
                    target=_ensure_account_terminal_in_background,
                    args=(dict(account),),
                    daemon=True,
                ).start()
            return self._send(202, {"closes": created, "count": len(created)})
        match = re.fullmatch(r"/v1/commands/([0-9a-f-]+)/result", parsed.path)
        if match:
            if not ea_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                result = self._read_json()
                if not isinstance(result, dict) or result.get("status") not in {"placed", "rejected"}:
                    raise ValueError("status must be placed or rejected.")
                message = str(result.get("message", ""))[:500]
                ticket = str(result.get("ticket", ""))[:40]
            except (json.JSONDecodeError, ValueError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                existing = db.execute(
                    "SELECT status,ticket,result_message,login,mentor_id,source_position_id,symbol,order_type,volume "
                    "FROM orders WHERE id=?",
                    (match.group(1),),
                ).fetchone()
                if not existing:
                    return self._send(404, {"error": "Unknown order."})
                if existing["status"] != "claimed":
                    if (existing["status"] == result["status"] and
                            (existing["ticket"] or "") == ticket and
                            (existing["result_message"] or "") == message):
                        return self._send(200, {"status": "recorded", "replayed": True})
                    return self._send(409, {"error": "Order already has a different final result."})
                updated = db.execute(
                    "UPDATE orders SET status=?,ticket=?,result_message=?,updated_at=? WHERE id=? AND status='claimed'",
                    (result["status"], ticket or None, message, time.time(), match.group(1)),
                ).rowcount
                if (updated and result["status"] == "placed" and existing["mentor_id"]
                        and existing["source_position_id"] and ticket.isdigit()):
                    db.execute(
                        "INSERT OR IGNORE INTO copied_positions(mentor_id,source_position_id,follower_login,follower_ticket,updated_at) "
                        "VALUES(?,?,?,?,?)",
                        (existing["mentor_id"], existing["source_position_id"], existing["login"], ticket, time.time()),
                    )
            if not updated:
                return self._send(404, {"error": "Unknown or already completed order."})
            if result["status"] == "placed":
                _post_push_notification({
                    "login": existing["login"],
                    "symbol": existing["symbol"],
                    "side": "buy" if "BUY" in existing["order_type"] else "sell",
                    "volume": existing["volume"],
                })
            return self._send(200, {"status": "recorded"})
        match = re.fullmatch(r"/v1/closes/([0-9a-f-]+)/result", parsed.path)
        if match:
            if not ea_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                result = self._read_json()
                if not isinstance(result, dict) or result.get("status") not in CLOSE_STATUSES:
                    raise ValueError("status must be closed or failed.")
                message = str(result.get("message", ""))[:500]
            except (json.JSONDecodeError, ValueError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                existing = db.execute(
                    "SELECT status,result_message,login,mentor_id,source_position_id,ticket FROM closes WHERE id=?",
                    (match.group(1),),
                ).fetchone()
                if not existing:
                    return self._send(404, {"error": "Unknown close request."})
                if existing["status"] != "claimed":
                    if existing["status"] == result["status"] and (existing["result_message"] or "") == message:
                        return self._send(200, {"status": "recorded", "replayed": True})
                    return self._send(409, {"error": "Close request already has a different final result."})
                updated = db.execute(
                    "UPDATE closes SET status=?,result_message=?,updated_at=? WHERE id=? AND status='claimed'",
                    (result["status"], message, time.time(), match.group(1)),
                ).rowcount
                if updated and result["status"] == "closed" and existing["mentor_id"]:
                    db.execute(
                        "DELETE FROM copied_positions WHERE mentor_id=? AND source_position_id=? "
                        "AND follower_login=? AND follower_ticket=?",
                        (existing["mentor_id"], existing["source_position_id"],
                         existing["login"], existing["ticket"]),
                    )
            if not updated:
                return self._send(404, {"error": "Unknown or already completed close request."})
            return self._send(200, {"status": "recorded"})
        if parsed.path == "/v1/prices":
            authorization = self.headers.get("Authorization", "")
            if not ea_authed(authorization):
                return self._send(401, {"error": "Unauthorized"})
            try:
                payload = self._read_json()
                login, ticks = validate_ticks(payload)
                has_positions, positions = validate_positions(payload)
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                account = db.execute("SELECT role FROM accounts WHERE login=?", (login,)).fetchone()
                mentor = db.execute(
                    "SELECT 1 FROM mentors WHERE login=? AND is_active=1", (login,)
                ).fetchone()
                is_mentor = bool(mentor or (account and account["role"] == "mentor"))
                if is_mentor and not auth_matches(authorization, BRIDGE_KEY):
                    return self._send(401, {"error": "Mentor price reports require the platform bridge key."})
                if not account and not mentor:
                    return self._send(403, {"error": "Price login is not a registered SkuD account."})
                now = time.time()
                db.executemany(
                                        "INSERT INTO prices(login,symbol,bid,ask,volume_min,volume_max,volume_step,volume_limits_known,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(login,symbol) DO UPDATE SET "
                                        "bid=excluded.bid,ask=excluded.ask,volume_min=excluded.volume_min,"
                                        "volume_max=excluded.volume_max,volume_step=excluded.volume_step,"
                                        "volume_limits_known=excluded.volume_limits_known,updated_at=excluded.updated_at",
                                        [(login, tick["symbol"], tick["bid"], tick["ask"], tick["volume_min"],
                                            tick["volume_max"], tick["volume_step"], int(tick["volume_limits_known"]), now) for tick in ticks],
                )
                if has_positions:
                    db.execute("DELETE FROM positions WHERE login=?", (login,))
                if positions:
                    db.executemany(
                        "INSERT INTO positions(login,ticket,symbol,pos_type,volume,updated_at) VALUES(?,?,?,?,?,?)",
                        [(login, pos["ticket"], pos["symbol"], pos["type"], pos["volume"], now) for pos in positions],
                    )
            return self._send(200, {"status": "recorded", "count": len(ticks), "positions": len(positions)})
        if parsed.path == "/v1/terminal/status":
            if not ea_authed(self.headers.get("Authorization", "")):
                return self._send(401, {"error": "Unauthorized"})
            try:
                status = self._read_json()
                login = str(status.get("login", ""))
                connected_value = status.get("connected")
                if not isinstance(connected_value, bool):
                    return self._send(400, {"error": "connected must be a boolean."})
                connected = connected_value
                message = str(status.get("message", ""))[:200]
                server = str(status.get("server", ""))[:128]
                margin_mode = str(status.get("margin_mode", "")).strip().lower()
                trading_allowed = bool(status.get("trading_allowed", False))
                try:
                    balance = float(status.get("balance", 0))
                except (TypeError, ValueError):
                    return self._send(400, {"error": "balance must be a number."})
                currency = str(status.get("currency", ""))[:16]
                if margin_mode not in {"", "unknown", "hedging", "netting", "exchange"}:
                    return self._send(400, {"error": "margin_mode must be hedging, netting, exchange, or unknown."})
                if not math.isfinite(balance):
                    return self._send(400, {"error": "balance must be finite."})
                heartbeat_at = time.time()
            except (json.JSONDecodeError, ValueError, AttributeError) as error:
                return self._send(400, {"error": str(error)})
            with db_session() as db:
                known = db.execute("SELECT 1 FROM accounts WHERE login=?", (login,)).fetchone()
                if not known:
                    return self._send(403, {"error": "Heartbeat login is not a registered SkuD account."})
                mentor_account = db.execute(
                    "SELECT 1 FROM mentors m JOIN accounts a ON a.login=m.login "
                    "WHERE m.login=? AND m.is_active=1 AND a.is_active=1 AND a.role='mentor'",
                    (login,),
                ).fetchone()
                previous = db.execute(
                    "SELECT connected,ever_connected FROM terminal_status WHERE login=?", (login,)
                ).fetchone()
                db.execute(
                    "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_ea_connected,last_seen,message,server,balance,currency,margin_mode,balance_updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(login) DO UPDATE SET connected=excluded.connected,last_seen=excluded.last_seen,"
                    "trading_allowed=excluded.trading_allowed,ever_connected=MAX(terminal_status.ever_connected,excluded.connected),"
                    "last_ea_connected=excluded.last_ea_connected,"
                    "message=excluded.message,server=excluded.server,"
                    "balance=CASE WHEN excluded.connected=1 THEN excluded.balance ELSE terminal_status.balance END,"
                    "balance_updated_at=CASE WHEN excluded.connected=1 THEN excluded.balance_updated_at "
                    "ELSE terminal_status.balance_updated_at END,"
                    "currency=CASE WHEN excluded.connected=1 THEN excluded.currency ELSE terminal_status.currency END,"
                    "margin_mode=CASE WHEN excluded.margin_mode IN ('hedging','netting','exchange') "
                    "THEN excluded.margin_mode ELSE terminal_status.margin_mode END",
                    (login, int(connected), int(trading_allowed), int(connected), int(connected), heartbeat_at,
                     message, server, balance, currency, margin_mode, heartbeat_at),
                )
            if connected and mentor_account:
                _deferred_student_launches.set()
            _log_status_transition(
                login,
                None if previous is None else bool(previous["connected"]),
                bool(previous["ever_connected"]) if previous is not None else False,
                connected, server, balance, currency, margin_mode,
            )
            return self._send(200, {"status": "recorded"})
        return self._send(404, {"error": "Not found"})


_auth_fail_log_at: dict[str, float] = {}
AUTH_FAIL_LOG_COOLDOWN = 1800.0


def _log_status_transition(login: str, prev_connected: bool | None, ever_connected: bool,
                           connected: bool, server: str, balance: float,
                           currency: str, margin_mode: str) -> None:
    """Log broker-connection transitions once per change, never per heartbeat:
    heartbeats arrive every 10s per terminal, so steady states stay silent."""
    if prev_connected is not None and prev_connected == connected:
        return
    if connected:
        LOG.info("Login %s is now connected to %s (balance %.2f %s, %s).",
                 login, server or "unknown", balance, currency or "",
                 margin_mode or "mode unknown")
        return
    now = time.time()
    if now - _auth_fail_log_at.get(login, 0.0) < AUTH_FAIL_LOG_COOLDOWN:
        return
    _auth_fail_log_at[login] = now
    if ever_connected:
        LOG.info("Login %s lost its broker connection on %s.", login, server or "unknown")
    else:
        LOG.warning("Login %s: broker login failed on %s — check the MT5 login, "
                    "trading password, and exact server name.", login, server or "unknown")


def _load_push_settings(settings_path: Path | None = None) -> tuple[str, str]:
    """Push-alert settings: environment variables win, then push-notify.json
    next to this file. The file lives inside the SkuD folder so the settings
    survive a move to a new server along with everything else."""
    url = os.environ.get("SKUD_PUSH_URL", "").strip()
    secret = os.environ.get("SKUD_PUSH_SECRET", "").strip()
    if url and secret:
        return url, secret
    path = settings_path or (ROOT / "push-notify.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return url, secret
    return (url or str(data.get("url", "")).strip(),
            secret or str(data.get("secret", "")).strip())


PUSH_NOTIFY_URL, PUSH_NOTIFY_SECRET = _load_push_settings()


def _post_push_notification(payload: dict) -> None:
    """Fire-and-forget trade alert to the web app. Notifications must never
    block or break order processing, so delivery runs on a daemon thread and
    every failure is swallowed into a warning."""
    if not PUSH_NOTIFY_URL or not PUSH_NOTIFY_SECRET:
        return
    def worker() -> None:
        try:
            request = urllib.request.Request(
                PUSH_NOTIFY_URL,
                data=json.dumps(payload).encode(),
                headers={"Authorization": f"Bearer {PUSH_NOTIFY_SECRET}",
                         "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=8) as response:
                response.read()
        except Exception as error:
            LOG.warning("Trade push for login %s could not be delivered: %s",
                        payload.get("login"), error)
    threading.Thread(target=worker, daemon=True).start()


def _run_batch(batch_size: int) -> None:
    try:
        result = launch_missing_batch(batch_size)
    except RuntimeError as error:
        LOG.error("Batch launch skipped because running terminals could not be enumerated: %s", error)
        return
    for account in result["results"]:
        if account["status"] == "failed":
            LOG.error("Batch launch failed for login %s: %s", account["login"], account["message"])
    if result["remaining"] > 0:
        LOG.info(
            "Batch: %d launched, %d already running, %d deferred until SkuD Turbo is ready, %d failed — "
            "%d still pending. Press Enter for the next batch.",
            result["launch_requested"], result["already_running"], result["deferred"],
            result["failed"], result["remaining"],
        )
    else:
        LOG.info(
            "Batch: %d launched, %d already running, %d deferred until SkuD Turbo is ready, %d failed.",
            result["launch_requested"], result["already_running"], result["deferred"], result["failed"],
        )
        _boot_launches_complete.set()


def _launch_single_login(login: str) -> None:
    """Launch one account's terminal by login, refusing unknown or deactivated
    accounts. Used by the single-launch bring-up mode."""
    with db_session() as db:
        account = db.execute("SELECT * FROM accounts WHERE login=?", (login,)).fetchone()
    if not account:
        LOG.warning("Single launch: no account is registered with login %s.", login)
        return
    if not account["is_active"]:
        LOG.warning("Single launch: account %s is deactivated. Reconnect it from the app first.", login)
        return
    ok, message = _ensure_account_terminal(account)
    if ok:
        # An explicit single-launch is the operator waking this account.
        with db_session() as db:
            db.execute("UPDATE accounts SET asleep=0,updated_at=? WHERE login=?", (time.time(), login))
        _check_failures.pop(login, None)
        _next_check_at.pop(login, None)
        LOG.info("Single launch for login %s: %s", login, message)
    else:
        LOG.error("Single launch for login %s failed: %s", login, message)


def _batch_loop(batch_size: int) -> None:
    _run_batch(batch_size)
    while True:
        try:
            input()
        except EOFError:
            return
        _run_batch(batch_size)


def _single_launch_loop(initial_login: str = "") -> None:
    if initial_login:
        _launch_single_login(initial_login)
    while True:
        try:
            entered = input("Type an MT5 login to launch only that terminal: ").strip()
        except EOFError:
            return
        if not entered:
            continue
        if not entered.isdigit():
            LOG.warning("Single launch: %r is not a valid MT5 login (digits only).", entered)
            continue
        _launch_single_login(entered)


class BridgeServer(ThreadingHTTPServer):
    # Dozens of EAs poll concurrently; the default listen backlog (5) refuses
    # connections under bursts, which Caddy surfaces as 502s while the bridge
    # is actually alive.
    request_queue_size = 128
    daemon_threads = True


_zero_since: dict[str, float] = {}
_last_woken_login: str | None = None
_last_woken_at: float = 0.0
_check_failures: dict[str, int] = {}
_next_check_at: dict[str, float] = {}
# Set once the boot bring-up (batch Enter-walk or reconcile pass) has finished;
# the funds rotation waits for it so checks never interleave with launches.
_boot_launches_complete = threading.Event()


def _pause_zero_balance_terminal(row: sqlite3.Row, now: float, reason: str) -> bool:
    try:
        tm.stop_account_terminal(row["folder_path"])
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        LOG.warning("Could not pause zero-balance terminal %s: %s", row["login"], error)
        return False
    with db_session() as db:
        db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login=?", (now, row["login"]))
    _zero_since.pop(row["login"], None)
    LOG.info("Login %s: %s — terminal paused to free resources. It restarts automatically when funds arrive.",
             row["login"], reason)
    return True


def patrol_zero_balances(now: float | None = None) -> None:
    """Pause running student terminals that cannot copy — netting-mode accounts
    (immediately: a fresh heartbeat makes it definitive) and accounts that have
    reported a zero balance continuously for ZERO_BALANCE_SLEEP_AFTER — freeing
    their RAM/CPU until the funds rotation finds them ready."""
    now = time.time() if now is None else now
    with db_session() as db:
        rows = db.execute(
            "SELECT a.login,a.folder_path,a.asleep,ts.balance,ts.last_seen,ts.margin_mode FROM accounts a "
            "LEFT JOIN terminal_status ts ON ts.login=a.login "
            "WHERE a.is_active=1 AND a.role='student'"
        ).fetchall()
    try:
        running = tm.running_logins(ttl=0)
    except RuntimeError:
        return
    for row in rows:
        if row["asleep"]:
            continue
        fresh = row["last_seen"] is not None and now - row["last_seen"] < HEARTBEAT_STALE_SEC * 4
        if not fresh or row["login"] not in running:
            _zero_since.pop(row["login"], None)
            continue
        if (row["margin_mode"] or "") in {"netting", "exchange"}:
            # The account mode cannot hold copied positions; parking it stops
            # pointless order failures until the client switches to hedging.
            _pause_zero_balance_terminal(
                row, now,
                f"account is in {row['margin_mode']} mode — copy trading requires hedging",
            )
            continue
        if (row["balance"] or 0) < MIN_BALANCE_USD:
            first_seen = _zero_since.setdefault(row["login"], now)
            if now - first_seen >= ZERO_BALANCE_SLEEP_AFTER:
                _pause_zero_balance_terminal(
                    row, now,
                    f"balance below ${MIN_BALANCE_USD:.2f} for over {ZERO_BALANCE_SLEEP_AFTER / 60:.0f} minutes",
                )
        else:
            _zero_since.pop(row["login"], None)


def funds_check_pass(now: float | None = None) -> None:
    """One step of the continuous one-by-one funds rotation over paused
    accounts: judge the account woken last pass (ready accounts resume copying,
    the rest are paused again with a growing re-check backoff so accounts whose
    terminals never report don't churn the server), then wake the next in line."""
    global _last_woken_login, _last_woken_at
    now = time.time() if now is None else now
    with db_session() as db:
        rows = db.execute(
            "SELECT a.*,ts.balance,ts.last_seen,ts.currency,ts.margin_mode FROM accounts a "
            "LEFT JOIN terminal_status ts ON ts.login=a.login "
            "WHERE a.is_active=1 AND a.role='student' AND a.asleep=1"
        ).fetchall()

    evaluated_login = None
    if _last_woken_login:
        evaluated_login = _last_woken_login
        _last_woken_login = None
        row = next((r for r in rows if r["login"] == evaluated_login), None)
        if row:
            # Only a heartbeat from AFTER the wake proves the terminal is up;
            # a stale pre-wake heartbeat must not pass the funds check.
            fresh = row["last_seen"] is not None and row["last_seen"] >= _last_woken_at - 30
            hedging = (row["margin_mode"] or "") == "hedging"
            funded = (row["balance"] or 0) >= MIN_BALANCE_USD
            if fresh and hedging and funded:
                with db_session() as db:
                    db.execute("UPDATE accounts SET asleep=0,updated_at=? WHERE login=?", (now, row["login"]))
                LOG.info("Login %s is ready to copy (%.2f %s, hedging) — terminal stays up, copying resumed.",
                         row["login"], row["balance"], row["currency"] or "")
                _check_failures.pop(row["login"], None)
                _next_check_at.pop(row["login"], None)
            else:
                reason = "still no funds" if hedging else f"still {(row['margin_mode'] or 'unknown')} mode"
                if not _pause_zero_balance_terminal(row, now, reason):
                    return
                failures = _check_failures.get(row["login"], 0) + 1
                _check_failures[row["login"]] = failures
                backoff = min(ZERO_BALANCE_CHECK_INTERVAL * (4 ** min(failures, 5)), 6 * 3600)
                _next_check_at[row["login"]] = now + backoff
                LOG.info("Login %s: %s — terminal paused again (next check in %.0f min).",
                         row["login"], reason, backoff / 60)
                if failures == 5:
                    LOG.warning(
                        "Login %s has failed %d funds checks — its terminal never reports. "
                        "Check the client's MT5 login, password, and server.",
                        row["login"], failures,
                    )

    pool = [
        row for row in rows
        if row["login"] != evaluated_login and _next_check_at.get(row["login"], 0) <= now
    ]
    if pool:
        candidate = min(pool, key=lambda r: r["updated_at"] or 0)
        try:
            launched, message = _ensure_account_terminal(candidate)
        except Exception as error:
            LOG.warning("Funds check for paused login %s could not launch its terminal: %s",
                        candidate["login"], error)
            return
        if launched:
            _last_woken_login = candidate["login"]
            _last_woken_at = now
            LOG.info("Checking funds for paused login %s (one-by-one rotation).", candidate["login"])
        else:
            LOG.warning("Funds check for paused login %s failed to launch: %s",
                        candidate["login"], message)


def expire_stale_orders(now: float | None = None) -> None:
    """Globally expire stale queued orders and orphaned claims. The per-poll
    sweep in /v1/commands/next only covers terminals that poll; this catches
    orders for terminals that never come back, so every mentor trade reaches a
    final state and gets its delivery receipt."""
    now = time.time() if now is None else now
    with db_session() as db:
        expired = db.execute(
            "UPDATE orders SET status='failed',result_message=?,updated_at=? "
            "WHERE status='queued' AND created_at<?",
            (
                f"Order expired: it waited more than {ORDER_TTL_SECONDS:.0f}s for the terminal, "
                "so it was not executed as a stale trade.",
                now, now - ORDER_TTL_SECONDS,
            ),
        ).rowcount
        orphaned = db.execute(
            "UPDATE orders SET status='failed',result_message=?,updated_at=? "
            "WHERE status='claimed' AND updated_at<?",
            (
                "Terminal stopped before reporting a result; not retried to avoid a duplicate trade.",
                now, now - CLAIM_TIMEOUT_SECONDS,
            ),
        ).rowcount
    if expired or orphaned:
        LOG.info("Order sweep: %d stale queued order(s) expired, %d orphaned claim(s) failed.",
                 expired, orphaned)


def classify_zero_balance_sleepers() -> None:
    """At boot, accounts whose last reported balance was zero start paused and
    go straight into the one-by-one funds rotation, so a bring-up only launches
    accounts that can actually trade instead of the whole fleet at once."""
    try:
        running = tm.running_logins(ttl=0)
    except RuntimeError:
        running = set()
    placeholders = ",".join("?" for _ in running)
    exclude_running = f"AND login NOT IN ({placeholders})" if running else ""
    with db_session() as db:
        marked = db.execute(
            "UPDATE accounts SET asleep=1,updated_at=? WHERE is_active=1 AND asleep=0 AND role='student' "
            "AND (login IN (SELECT login FROM terminal_status WHERE balance_updated_at IS NOT NULL AND balance<?) "
            "OR login IN (SELECT login FROM terminal_status WHERE margin_mode IN ('netting','exchange'))) "
            f"{exclude_running}",
            (time.time(), MIN_BALANCE_USD, *running),
        ).rowcount
    if marked:
        LOG.info("Boot: %d account(s) last reported a low balance (under $%.2f) or netting mode — starting paused; "
                 "the funds rotation will check them one by one.", marked, MIN_BALANCE_USD)


def _zero_balance_patrol_loop() -> None:
    while True:
        time.sleep(ZERO_BALANCE_PATROL_INTERVAL)
        try:
            patrol_zero_balances()
        except Exception as error:  # never let the patrol thread die
            LOG.error("Zero-balance patrol failed: %s", error)


def _funds_check_loop() -> None:
    # Wait for the boot bring-up (batches or reconcile) to finish first so
    # funds checks never interleave with launches; never wait forever.
    if not _boot_launches_complete.wait(timeout=3600):
        LOG.info("Funds rotation starting — boot bring-up still unfinished after 60 minutes.")
    while True:
        time.sleep(ZERO_BALANCE_CHECK_INTERVAL)
        try:
            funds_check_pass()
        except Exception as error:  # never let the funds loop die
            LOG.error("Funds check failed: %s", error)


# Seconds to wait after an operator launch/restart before confirming the
# terminal is actually still running (catches instant-exit slots).
LAUNCH_VERIFY_DELAY_SEC = float(os.environ.get("SKUD_LAUNCH_VERIFY_DELAY", "8"))


_restart_dark_lock = threading.Lock()
_restart_dark_active = False


def restart_dark_terminals(now: float | None = None) -> dict:
    """Restart every active student terminal that is not reporting (not running,
    or heartbeat gone stale): stop it if it is running, then relaunch it. Runs
    one account at a time with the normal launch stagger, so the server load is
    the same as a batch bring-up, never a spike."""
    now = time.time() if now is None else now
    with db_session() as db:
        rows = db.execute(
            "SELECT a.*,ts.last_seen FROM accounts a "
            "LEFT JOIN terminal_status ts ON ts.login=a.login "
            "WHERE a.is_active=1 AND a.asleep=0 AND a.role='student'"
        ).fetchall()
    try:
        running = tm.running_logins(ttl=0)
    except RuntimeError:
        running = set()
    dark = [
        row for row in rows
        if row["last_seen"] is None or now - row["last_seen"] >= HEARTBEAT_STALE_SEC * 4
    ]
    restarted: list[str] = []
    failed: list[dict] = []
    for row in dark:
        login = row["login"]
        try:
            readiness_error = _mentor_readiness_error(row, running=running)
            if readiness_error:
                _deferred_student_launches.set()
                message = f"Student terminal restart blocked: {readiness_error}"
                failed.append({"login": login, "message": message})
                continue
            if login in running:
                tm.stop_account_terminal(row["folder_path"])
            mark_terminal_restarting(
                login, "MT5 restarting; waiting for a fresh EA heartbeat."
            )
            ok, message = _ensure_account_terminal(row, running=running)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            ok, message = False, str(error)[:200]
        if ok:
            restarted.append(login)
            _check_failures.pop(login, None)
            _next_check_at.pop(login, None)
        else:
            failed.append({"login": login, "message": message})
    LOG.info(
        "Restart-dark pass: %d dark account(s), %d restarted, %d failed.",
        len(dark), len(restarted), len(failed),
    )
    for item in failed:
        LOG.warning("Restart-dark failed for %s: %s", item["login"], item["message"])
    return {"dark": len(dark), "restarted": len(restarted), "failed": failed}


def _restart_dark_worker() -> None:
    global _restart_dark_active
    try:
        restart_dark_terminals()
    except Exception as error:  # never let the worker die silently
        LOG.error("Restart-dark pass failed: %s", error)
    finally:
        with _restart_dark_lock:
            _restart_dark_active = False


# The bridge periodically restarts terminals that stopped reporting (wedged
# EAs), one at a time with the normal stagger. 0 disables the schedule.
RESTART_DARK_INTERVAL = float(os.environ.get("SKUD_RESTART_DARK_INTERVAL", "7200"))


def _trigger_restart_dark() -> bool:
    """Start a restart-dark pass in the background; False if one is running."""
    global _restart_dark_active
    with _restart_dark_lock:
        if _restart_dark_active:
            return False
        _restart_dark_active = True
    threading.Thread(target=_restart_dark_worker, daemon=True).start()
    return True


def _restart_dark_loop() -> None:
    while True:
        time.sleep(RESTART_DARK_INTERVAL)
        try:
            if _trigger_restart_dark():
                LOG.info("Scheduled restart-dark pass started.")
        except Exception as error:  # never let the loop die
            LOG.error("Scheduled restart-dark pass failed to start: %s", error)


def _launch_and_verify(account: sqlite3.Row) -> tuple[bool, str]:
    """Launch a terminal and confirm it survives the first few seconds, so the
    admin gets the real outcome instead of an optimistic 'launched'."""
    ok, message = _ensure_account_terminal(account)
    if not ok:
        return False, message
    if LAUNCH_VERIFY_DELAY_SEC > 0:
        time.sleep(LAUNCH_VERIFY_DELAY_SEC)
    try:
        if account["login"] not in tm.running_logins(ttl=0):
            LOG.error("Login %s terminal exited immediately after launch.", account["login"])
            return False, (
                "The terminal started but exited immediately. Check Windows Defender quarantine "
                "and Event Viewer for this slot, or delete the slot folder and wake it again."
            )
    except RuntimeError:
        pass  # could not verify; report the launch as-is
    return True, message


def _log_dir() -> Path:
    return Path(os.environ.get("SKUD_LOG_DIR", ROOT / "logs"))


def _log_files() -> list[str]:
    directory = _log_dir()
    files = []
    if (directory / "bridge.log").exists():
        files.append("current")
    for path in sorted(directory.glob("bridge.log.*"), reverse=True):
        suffix = path.name[len("bridge.log."):]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", suffix):
            files.append(suffix)
    return files


def _tail_log(file_key: str, contains: str, max_lines: int) -> tuple[list[str], bool] | None:
    """Last `max_lines` lines of a bridge log file (optionally substring-
    filtered, case-insensitive). Reads at most the last 2 MB of the file so a
    busy day's log opens instantly."""
    directory = _log_dir()
    path = directory / ("bridge.log" if file_key == "current" else f"bridge.log.{file_key}")
    if not path.is_file():
        return None
    truncated = path.stat().st_size > 2_000_000
    with path.open("rb") as handle:
        if truncated:
            handle.seek(-2_000_000, 2)
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if truncated and lines:
        lines = lines[1:]  # drop the partial first line
    if contains:
        needle = contains.casefold()
        lines = [line for line in lines if needle in line.casefold()]
    return lines[-max_lines:], truncated


def summarize_deliveries(backfill: bool = False) -> None:
    """Log one delivery receipt per mentor trade once every copy has reached a
    final state: how many clients took the trade and why the rest did not.
    backfill=True marks pre-existing history without logging it."""
    with db_session() as db:
        rows = db.execute(
            "SELECT mentor_id,source_position_id,symbol,order_type,volume,"
            "COUNT(*) AS total,"
            "SUM(CASE WHEN status='placed' THEN 1 ELSE 0 END) AS placed,"
            "SUM(CASE WHEN status='rejected' AND COALESCE(result_message,'') LIKE 'Insufficient margin%' THEN 1 ELSE 0 END) AS margin_blocked,"
            "SUM(CASE WHEN status='rejected' AND COALESCE(result_message,'') NOT LIKE 'Insufficient margin%' THEN 1 ELSE 0 END) AS rejected,"
            "SUM(CASE WHEN status='failed' AND COALESCE(result_message,'') LIKE 'Risk limit%' THEN 1 ELSE 0 END) AS risk_capped,"
            "SUM(CASE WHEN status='failed' AND COALESCE(result_message,'') LIKE 'Order expired%' THEN 1 ELSE 0 END) AS expired,"
            "SUM(CASE WHEN status='failed' AND COALESCE(result_message,'') LIKE '%hedging%' THEN 1 ELSE 0 END) AS netting_blocked,"
            "SUM(CASE WHEN status='failed' AND COALESCE(result_message,'') NOT LIKE 'Risk limit%' "
            "AND COALESCE(result_message,'') NOT LIKE 'Order expired%' "
            "AND COALESCE(result_message,'') NOT LIKE '%hedging%' THEN 1 ELSE 0 END) AS other_failed,"
            "SUM(CASE WHEN status IN ('queued','claimed') THEN 1 ELSE 0 END) AS pending "
            "FROM orders WHERE mentor_id!='' AND source_position_id!='' "
            "GROUP BY mentor_id,source_position_id"
        ).fetchall()
        for row in rows:
            if row["pending"]:
                continue
            key = f"{row['mentor_id']}:{row['source_position_id']}"
            if db.execute("SELECT 1 FROM delivery_logs WHERE event_key=?", (key,)).fetchone():
                continue
            db.execute("INSERT INTO delivery_logs(event_key,summarized_at) VALUES(?,?)", (key, time.time()))
            if not backfill:
                LOG.info(
                    "Delivery %s %s %.2f (mentor position %s): %d/%d placed — "
                    "%d insufficient-margin, %d risk-capped, %d expired offline, %d netting-blocked, "
                    "%d rejected by broker, %d other failed.",
                    row["symbol"], row["order_type"], row["volume"], row["source_position_id"],
                    row["placed"], row["total"], row["margin_blocked"], row["risk_capped"], row["expired"],
                    row["netting_blocked"], row["rejected"], row["other_failed"],
                )


def _delivery_summary_loop() -> None:
    while True:
        time.sleep(60)
        try:
            expire_stale_orders()
            summarize_deliveries()
        except Exception as error:  # never let the summary thread die
            LOG.error("Delivery summary failed: %s", error)


def _log_daily_summary() -> None:
    """Once a day, write a one-line health summary to the log so issues can be
    reviewed in the daily file without watching the console."""
    while True:
        time.sleep(86_400)
        try:
            day_ago = time.time() - 86_400
            with db_session() as db:
                placed = db.execute(
                    "SELECT COUNT(*) AS c FROM orders WHERE status='placed' AND updated_at>?", (day_ago,)
                ).fetchone()["c"]
                failed = db.execute(
                    "SELECT COUNT(*) AS c FROM orders WHERE status IN ('failed','rejected') AND updated_at>?",
                    (day_ago,),
                ).fetchone()["c"]
                queued = db.execute("SELECT COUNT(*) AS c FROM orders WHERE status='queued'").fetchone()["c"]
                active = db.execute("SELECT COUNT(*) AS c FROM accounts WHERE is_active=1").fetchone()["c"]
            try:
                running = len(tm.running_logins(ttl=0))
            except RuntimeError:
                running = -1
            LOG.info(
                "Daily summary (last 24h): %d orders placed, %d failed/rejected, %d still queued; "
                "%d active accounts, %d terminals running.",
                placed, failed, queued, active, running,
            )
        except Exception as error:  # never let the summary thread die
            LOG.error("Daily summary failed: %s", error)


def _host_metrics() -> dict:
    global _system_times_previous
    metrics = {
        "cpu_percent": None,
        "memory_total_bytes": None,
        "memory_available_bytes": None,
        "disk_total_bytes": None,
        "disk_free_bytes": None,
    }
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class FileTime(ctypes.Structure):
            _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", wintypes.DWORD),
                ("memory_load", wintypes.DWORD),
                ("total_phys", ctypes.c_ulonglong),
                ("available_phys", ctypes.c_ulonglong),
                ("total_page_file", ctypes.c_ulonglong),
                ("available_page_file", ctypes.c_ulonglong),
                ("total_virtual", ctypes.c_ulonglong),
                ("available_virtual", ctypes.c_ulonglong),
                ("available_extended_virtual", ctypes.c_ulonglong),
            ]

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            idle, kernel, user = FileTime(), FileTime(), FileTime()
            get_system_times = kernel32.GetSystemTimes
            get_system_times.argtypes = [
                ctypes.POINTER(FileTime), ctypes.POINTER(FileTime), ctypes.POINTER(FileTime),
            ]
            get_system_times.restype = wintypes.BOOL
            if not get_system_times(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                raise OSError(ctypes.get_last_error(), "GetSystemTimes failed")

            def filetime_value(value: FileTime) -> int:
                return (value.high << 32) | value.low

            idle_value = filetime_value(idle)
            total_value = filetime_value(kernel) + filetime_value(user)
            previous = _system_times_previous
            if previous:
                total_delta = total_value - previous[0]
                idle_delta = idle_value - previous[1]
                if total_delta > 0:
                    metrics["cpu_percent"] = round(
                        max(0.0, min(100.0, 100.0 * (total_delta - idle_delta) / total_delta)), 1
                    )
            _system_times_previous = (total_value, idle_value)

            memory = MemoryStatus()
            memory.length = ctypes.sizeof(memory)
            get_memory_status = kernel32.GlobalMemoryStatusEx
            get_memory_status.argtypes = [ctypes.POINTER(MemoryStatus)]
            get_memory_status.restype = wintypes.BOOL
            if not get_memory_status(ctypes.byref(memory)):
                raise OSError(ctypes.get_last_error(), "GlobalMemoryStatusEx failed")
            metrics["memory_total_bytes"] = int(memory.total_phys)
            metrics["memory_available_bytes"] = int(memory.available_phys)
        except (AttributeError, OSError) as error:
            LOG.warning("Could not sample Windows host metrics: %s", error)

    try:
        disk = shutil.disk_usage(DB_PATH.parent)
        metrics["disk_total_bytes"] = disk.total
        metrics["disk_free_bytes"] = disk.free
    except OSError as error:
        LOG.warning("Could not sample bridge database disk usage: %s", error)
    return metrics


def _collect_health_snapshot() -> dict:
    global _health_snapshot, _health_running_terminals, _health_duplicate_managed_slots
    global _health_terminal_scan_ok
    global _health_terminal_sampled_at, _health_last_process_scan
    now = time.time()
    host = _host_metrics()
    with db_session() as db:
        accounts = db.execute(
            """SELECT COUNT(*) AS active_accounts,
                COALESCE(SUM(CASE WHEN a.asleep=1 THEN 1 ELSE 0 END),0) AS sleeping_accounts,
                COALESCE(SUM(CASE WHEN a.asleep=0 AND ts.connected=1 AND ts.last_seen>=?
                    AND ts.server=a.server THEN 1 ELSE 0 END),0) AS ea_connected_accounts,
                COALESCE(SUM(CASE WHEN a.asleep=0 AND ts.connected=1 AND ts.trading_allowed=1
                    AND ts.margin_mode='hedging' AND ts.last_seen>=? AND ts.server=a.server
                    THEN 1 ELSE 0 END),0) AS copying_ready_accounts,
                COALESCE(SUM(CASE WHEN a.asleep=0
                    AND (ts.login IS NULL OR ts.last_seen<?)
                    THEN 1 ELSE 0 END),0) AS ea_stale_accounts,
                COALESCE(SUM(CASE WHEN a.asleep=0 AND ts.last_seen>=?
                    AND (ts.connected=0 OR ts.server!=a.server)
                    THEN 1 ELSE 0 END),0) AS ea_reported_disconnected_accounts
                FROM accounts a LEFT JOIN terminal_status ts ON ts.login=a.login
                WHERE a.is_active=1""",
            (
                now - HEARTBEAT_STALE_SEC,
                now - HEARTBEAT_STALE_SEC,
                now - HEARTBEAT_STALE_SEC,
                now - HEARTBEAT_STALE_SEC,
            ),
        ).fetchone()
        probe_count = db.execute(
            """SELECT COUNT(*) AS c FROM accounts a JOIN mt5_probe_balance p ON p.login=a.login
                WHERE a.role='student' AND a.is_active=1 AND a.asleep=0
                    AND p.checked_at>? AND lower(p.server)=lower(a.server)""",
            (now - PROBE_FRESH_SEC,),
        ).fetchone()["c"]
        queued_orders = db.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE status='queued'"
        ).fetchone()["c"]

    with _health_snapshot_lock:
        terminal_count = _health_running_terminals
        duplicate_managed_slots = _health_duplicate_managed_slots
        terminal_scan_ok = _health_terminal_scan_ok
        terminal_sampled_at = _health_terminal_sampled_at
    snapshot = {
        "sampled_at": now,
        "uptime_seconds": max(0, int(now - _health_started_at)),
        "host": host,
        "terminals": {
            **dict(accounts),
            "mt5_probe_confirmed_accounts": int(probe_count),
            "queued_orders": int(queued_orders),
            "running_terminals": terminal_count,
            "duplicate_managed_login_slots": duplicate_managed_slots,
            "terminal_process_scan_ok": terminal_scan_ok,
            "terminal_process_sampled_at": terminal_sampled_at,
        },
    }
    with _health_snapshot_lock:
        _health_snapshot = snapshot
    if now - _health_last_process_scan >= 300:
        _health_last_process_scan = now
        try:
            running_details = tm.running_terminal_details(ttl=0)
        except RuntimeError as error:
            LOG.warning("Could not sample running terminal count: %s", error)
            snapshot = {
                **snapshot,
                "terminals": {
                    **snapshot["terminals"],
                    "terminal_process_scan_ok": False,
                },
            }
            with _health_snapshot_lock:
                _health_terminal_scan_ok = False
                _health_snapshot = snapshot
        else:
            managed_root = tm.normalize_folder(str(tm.TERMINALS_DIR))
            managed_prefix = managed_root.rstrip("\\") + "\\"
            managed_login_folders: dict[str, set[str]] = {}
            for login, folder in running_details:
                if login and (folder == managed_root or folder.startswith(managed_prefix)):
                    managed_login_folders.setdefault(login, set()).add(folder)
            duplicate_managed_slots = sum(
                len(folders) - 1 for folders in managed_login_folders.values() if len(folders) > 1
            )
            terminal_sampled_at = time.time()
            snapshot = {
                **snapshot,
                "terminals": {
                    **snapshot["terminals"],
                    "running_terminals": len(running_details),
                    "duplicate_managed_login_slots": duplicate_managed_slots,
                    "terminal_process_scan_ok": True,
                    "terminal_process_sampled_at": terminal_sampled_at,
                },
            }
            with _health_snapshot_lock:
                _health_running_terminals = len(running_details)
                _health_duplicate_managed_slots = duplicate_managed_slots
                _health_terminal_scan_ok = True
                _health_terminal_sampled_at = terminal_sampled_at
                _health_snapshot = snapshot
    return snapshot


def _health_metrics_loop() -> None:
    while True:
        try:
            _collect_health_snapshot()
        except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
            LOG.warning("Health metrics sample failed: %s", error)
        time.sleep(30)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("SKUD_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if len(BRIDGE_KEY) < 32:
        raise SystemExit("Set SKUD_BRIDGE_KEY (32+ characters) before starting.")
    with db_session():
        pass
    reset_terminal_statuses_on_boot()
    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.TimedRotatingFileHandler(
        log_dir / "bridge.log", when="midnight", backupCount=30, encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(file_handler)
    LOG.info("Logging to %s (rotates daily at midnight, keeps 30 days).", log_dir / "bridge.log")
    threading.Thread(target=_log_daily_summary, daemon=True).start()
    threading.Thread(target=_health_metrics_loop, name="skud-health-metrics", daemon=True).start()
    summarize_deliveries(backfill=True)
    threading.Thread(target=_delivery_summary_loop, daemon=True).start()
    classify_zero_balance_sleepers()
    threading.Thread(target=_zero_balance_patrol_loop, daemon=True).start()
    threading.Thread(target=_funds_check_loop, daemon=True).start()
    if RESTART_DARK_INTERVAL > 0:
        threading.Thread(target=_restart_dark_loop, daemon=True).start()
    host = os.environ.get("SKUD_HOST", "127.0.0.1")
    port = int(os.environ.get("SKUD_PORT", "8765"))
    server = BridgeServer((host, port), BridgeHandler)
    LOG.info("SkuD bridge listening at http://%s:%d", host, port)
    if PUSH_NOTIFY_URL and PUSH_NOTIFY_SECRET:
        LOG.info("Trade push alerts enabled via %s", PUSH_NOTIFY_URL)
    else:
        LOG.info("Trade push alerts disabled (set SKUD_PUSH_URL/SKUD_PUSH_SECRET or push-notify.json).")
    batch_size = int(os.environ.get("SKUD_BOOT_BATCH_SIZE", "0") or "0")
    single_mode = os.environ.get("SKUD_BOOT_SINGLE", "0") == "1"
    single_login = os.environ.get("SKUD_BOOT_SINGLE_LOGIN", "").strip()
    if single_mode:
        LOG.info("Single-launch mode: no terminals start automatically; type MT5 logins in this window.")
        _boot_launches_complete.set()
        threading.Thread(target=_single_launch_loop, args=(single_login,), daemon=True).start()
    elif batch_size > 0:
        LOG.info("Batch bring-up enabled (%d per batch). First batch starts now; press Enter for the next.", batch_size)
        threading.Thread(target=_batch_loop, args=(batch_size,), daemon=True).start()
    elif os.environ.get("SKUD_RECONCILE_ON_BOOT", "1") == "1":
        force_refresh = os.environ.get("SKUD_REFRESH_TERMINALS_ON_BOOT", "0") == "1"
        start_reconciliation_in_background(force_refresh=force_refresh)
        threading.Thread(target=_deferred_student_launch_loop, name="skud-deferred-student-launches",
                         daemon=True).start()
    else:
        _boot_launches_complete.set()
    server.serve_forever()


if __name__ == "__main__":
    main()
