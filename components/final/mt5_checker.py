"""Low-rate, read-only balance checks for already-running managed MT5 terminals."""

from __future__ import annotations

import logging
import logging.handlers
import math
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import bridge
import terminal_manager as tm

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("SKUD_DB_PATH", bridge.DB_PATH))
STALE_HEARTBEAT_SEC = 90
PROBE_RECHECK_SEC = 120
PROBE_TIMEOUT_MS = 10_000
CHECK_INTERVAL_SEC = 30
MAX_ACCOUNTS_PER_PASS = 3
LOG = logging.getLogger("skud.mt5_checker")
_last_attempt_at: dict[str, float] = {}


def _ensure_probe_table() -> None:
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS mt5_probe_balance (
                login TEXT PRIMARY KEY,
                balance REAL NOT NULL,
                currency TEXT NOT NULL DEFAULT '',
                server TEXT NOT NULL DEFAULT '',
                checked_at REAL NOT NULL
            )"""
        )


def _due_accounts(now: float) -> list[sqlite3.Row]:
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT a.login,a.server,a.folder_path
                FROM accounts a
                LEFT JOIN terminal_status ts ON ts.login=a.login
                LEFT JOIN mt5_probe_balance p ON p.login=a.login
                WHERE a.role='student' AND a.is_active=1 AND a.asleep=0
                    AND COALESCE(ts.last_seen,0)<?
                    AND COALESCE(p.checked_at,0)<?
                ORDER BY COALESCE(p.checked_at,0),COALESCE(ts.last_seen,0)""",
            (now - STALE_HEARTBEAT_SEC, now - PROBE_RECHECK_SEC),
        ).fetchall()
    return rows


def read_terminal_account(
    mt5: Any,
    executable_path: str,
    expected_folder: str,
    expected_login: str,
    expected_server: str,
) -> dict[str, Any] | None:
    if not mt5.initialize(
        executable_path, portable=True, timeout=PROBE_TIMEOUT_MS
    ):
        LOG.info("Read-only MT5 check could not attach to login %s: %s", expected_login, mt5.last_error())
        return None

    try:
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        if not terminal or not account or not terminal.connected:
            return None

        terminal_path = tm.normalize_folder(str(terminal.path))
        expected_path = tm.normalize_folder(expected_folder)
        if terminal_path != expected_path:
            LOG.warning("Read-only MT5 check for login %s attached to an unexpected terminal path.", expected_login)
            return None
        if str(account.login) != expected_login:
            LOG.warning("Read-only MT5 check found a different login in the expected terminal slot.")
            return None
        if str(account.server).casefold() != expected_server.casefold():
            LOG.warning("Read-only MT5 check for login %s reported a different broker server.", expected_login)
            return None

        balance = float(account.balance)
        if not math.isfinite(balance):
            LOG.warning("Read-only MT5 check for login %s returned a non-finite balance.", expected_login)
            return None
        return {
            "login": expected_login,
            "balance": balance,
            "currency": str(account.currency),
            "server": str(account.server),
        }
    finally:
        mt5.shutdown()


def _save_probe_balance(result: dict[str, Any], checked_at: float) -> None:
    with sqlite3.connect(DB_PATH, timeout=30) as db:
        db.execute(
            """INSERT INTO mt5_probe_balance(login,balance,currency,server,checked_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(login) DO UPDATE SET
                    balance=excluded.balance,
                    currency=excluded.currency,
                    server=excluded.server,
                    checked_at=excluded.checked_at
                WHERE excluded.checked_at>mt5_probe_balance.checked_at""",
            (result["login"], result["balance"], result["currency"], result["server"], checked_at),
        )


def probe_due_accounts(
    mt5: Any,
    now: float | None = None,
) -> int:
    now = time.time() if now is None else now
    candidates = [
        account for account in _due_accounts(now)
        if now - _last_attempt_at.get(str(account["login"]), 0) >= PROBE_RECHECK_SEC
    ]
    if not candidates:
        return 0
    running_folders = tm.running_terminal_folders(ttl=0)
    saved = 0
    attempts = 0
    for account in candidates:
        login = str(account["login"])
        folder = tm.normalize_folder(account["folder_path"])
        if folder not in running_folders:
            continue
        _last_attempt_at[login] = now
        attempts += 1
        try:
            result = read_terminal_account(
                mt5,
                str(Path(account["folder_path"]) / "terminal64.exe"),
                account["folder_path"],
                login,
                account["server"],
            )
        except Exception:
            LOG.exception("Read-only MT5 check failed for login %s.", login)
            result = None
        if result is not None:
            checked_at = time.time()
            _save_probe_balance(result, checked_at)
            saved += 1
            LOG.info("Read-only MT5 check confirmed login %s.", login)
        if attempts >= MAX_ACCOUNTS_PER_PASS:
            break
    return saved


def _acquire_single_instance_lock(lock_path: Path):
    if os.name != "nt":
        raise OSError("The MT5 read-only checker can only run on Windows.")
    import msvcrt

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a+b")
    lock_file.seek(0, os.SEEK_END)
    if lock_file.tell() == 0:
        lock_file.write(b"0")
        lock_file.flush()
    lock_file.seek(0)
    try:
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock_file.close()
        return None
    return lock_file


def main() -> None:
    if os.name != "nt":
        raise SystemExit("The MT5 read-only checker can only run on Windows.")
    try:
        import MetaTrader5 as mt5
    except ImportError as error:
        raise SystemExit(
            "MetaTrader5 is not installed in this Python environment. "
            "Install the Windows MetaTrader5 package before enabling the checker."
        ) from error

    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "mt5-checker.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    LOG.addHandler(handler)

    lock_file = _acquire_single_instance_lock(DB_PATH.with_suffix(".probe.lock"))
    if lock_file is None:
        LOG.warning("Another MT5 read-only checker instance is already running.")
        return
    LOG.info(
        "Read-only MT5 checker started. It only examines slots detected as running and does not "
        "call bridge launch, restart, pause, or trade operations."
    )
    try:
        _ensure_probe_table()
        while True:
            try:
                probe_due_accounts(mt5)
            except (OSError, RuntimeError, sqlite3.Error) as error:
                LOG.warning("Read-only MT5 check pass failed: %s", error)
            time.sleep(CHECK_INTERVAL_SEC)
    finally:
        lock_file.close()


if __name__ == "__main__":
    main()
