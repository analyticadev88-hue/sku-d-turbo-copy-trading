import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mt5_checker


class FakeMetaTrader5:
    def __init__(self, login="123456", server="DerivSVG-Server-02", path="", connected=True):
        self.login = login
        self.server = server
        self.path = path
        self.connected = connected
        self.initialized_with = []
        self.shutdown_count = 0

    def initialize(self, *args, **kwargs):
        self.initialized_with.append((args, kwargs))
        return True

    def terminal_info(self):
        return SimpleNamespace(connected=self.connected, path=self.path)

    def account_info(self):
        return SimpleNamespace(
            login=self.login,
            server=self.server,
            balance=125.5,
            currency="USD",
        )

    def shutdown(self):
        self.shutdown_count += 1


class Mt5CheckerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "checker.sqlite3"
        self.folder = Path(self.temp_dir.name) / "Slot001"
        self.folder.mkdir()
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """CREATE TABLE accounts (
                    login TEXT PRIMARY KEY, server TEXT, folder_path TEXT, role TEXT, is_active INTEGER, asleep INTEGER
                )"""
            )
            db.execute("CREATE TABLE terminal_status(login TEXT PRIMARY KEY,last_seen REAL)")
            db.execute(
                """CREATE TABLE mt5_probe_balance (
                    login TEXT PRIMARY KEY,balance REAL,currency TEXT,server TEXT,checked_at REAL
                )"""
            )
            db.execute(
                "INSERT INTO accounts(login,server,folder_path,role,is_active,asleep) VALUES(?,?,?,?,?,?)",
                ("123456", "DerivSVG-Server-02", str(self.folder), "student", 1, 0),
            )
        self.db_patch = patch.object(mt5_checker, "DB_PATH", self.db_path)
        self.db_patch.start()
        mt5_checker._last_attempt_at.clear()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_probe_reads_only_a_matching_logged_in_terminal(self):
        fake_mt5 = FakeMetaTrader5(path=str(self.folder))
        result = mt5_checker.read_terminal_account(
            fake_mt5,
            str(self.folder / "terminal64.exe"),
            str(self.folder),
            "123456",
            "derivsvg-server-02",
        )
        self.assertEqual(result, {
            "login": "123456",
            "balance": 125.5,
            "currency": "USD",
            "server": "DerivSVG-Server-02",
        })
        self.assertEqual(fake_mt5.shutdown_count, 1)
        self.assertEqual(fake_mt5.initialized_with[0][1], {"portable": True, "timeout": 10_000})

    def test_probe_rejects_an_unexpected_login_and_closes_the_api_session(self):
        fake_mt5 = FakeMetaTrader5(login="654321", path=str(self.folder))
        result = mt5_checker.read_terminal_account(
            fake_mt5,
            str(self.folder / "terminal64.exe"),
            str(self.folder),
            "123456",
            "DerivSVG-Server-02",
        )
        self.assertIsNone(result)
        self.assertEqual(fake_mt5.shutdown_count, 1)

    def test_probe_never_initializes_when_the_exact_slot_is_not_running(self):
        fake_mt5 = FakeMetaTrader5(path=str(self.folder))
        with patch.object(mt5_checker.tm, "running_terminal_folders", return_value=set()):
            saved = mt5_checker.probe_due_accounts(fake_mt5, now=1000)
        self.assertEqual(saved, 0)
        self.assertEqual(fake_mt5.initialized_with, [])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mt5_probe_balance").fetchone()[0], 0)

    def test_checker_probes_all_eligible_running_accounts(self):
        second_folder = Path(self.temp_dir.name) / "Slot002"
        second_folder.mkdir()
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO accounts(login,server,folder_path,role,is_active,asleep) VALUES(?,?,?,?,?,?)",
                ("654321", "DerivSVG-Server-02", str(second_folder), "student", 1, 0),
            )
        normalized_folders = {
            mt5_checker.tm.normalize_folder(str(self.folder)),
            mt5_checker.tm.normalize_folder(str(second_folder)),
        }
        results = []

        def read_account(_mt5, _executable, folder, login, server):
            results.append(login)
            return {"login": login, "balance": 10, "currency": "USD", "server": server}

        with patch.object(
            mt5_checker.tm,
            "running_terminal_folders",
            return_value=normalized_folders,
        ), patch.object(mt5_checker, "read_terminal_account", side_effect=read_account):
            saved = mt5_checker.probe_due_accounts(FakeMetaTrader5(), now=1000)
        self.assertEqual(saved, 2)
        self.assertCountEqual(results, ["123456", "654321"])
        with sqlite3.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mt5_probe_balance").fetchone()[0], 2)

    def test_checker_caps_failed_attach_attempts_per_pass(self):
        folders = {mt5_checker.tm.normalize_folder(str(self.folder))}
        with sqlite3.connect(self.db_path) as db:
            for index in range(2, 7):
                folder = Path(self.temp_dir.name) / f"Slot{index:03d}"
                folder.mkdir()
                folders.add(mt5_checker.tm.normalize_folder(str(folder)))
                db.execute(
                    "INSERT INTO accounts(login,server,folder_path,role,is_active,asleep) VALUES(?,?,?,?,?,?)",
                    (str(123456 + index), "DerivSVG-Server-02", str(folder), "student", 1, 0),
                )

        attempts = []
        with patch.object(
            mt5_checker.tm, "running_terminal_folders", return_value=folders
        ), patch.object(
            mt5_checker, "read_terminal_account",
            side_effect=lambda _mt5, _executable, _folder, login, _server: attempts.append(login),
        ):
            saved = mt5_checker.probe_due_accounts(FakeMetaTrader5(), now=1000)

        self.assertEqual(saved, 0)
        self.assertEqual(len(attempts), mt5_checker.MAX_ACCOUNTS_PER_PASS)

    def test_probe_persists_only_the_separate_balance_record(self):
        fake_mt5 = FakeMetaTrader5(path=str(self.folder))
        normalized_folder = mt5_checker.tm.normalize_folder(str(self.folder))
        with patch.object(
            mt5_checker.tm, "running_terminal_folders", return_value={normalized_folder}
        ):
            saved = mt5_checker.probe_due_accounts(fake_mt5, now=1000)
        self.assertEqual(saved, 1)
        with sqlite3.connect(self.db_path) as db:
            probe = db.execute(
                "SELECT balance,currency,server FROM mt5_probe_balance WHERE login='123456'"
            ).fetchone()
            terminal_status_count = db.execute("SELECT COUNT(*) FROM terminal_status").fetchone()[0]
        self.assertEqual(probe, (125.5, "USD", "DerivSVG-Server-02"))
        self.assertEqual(terminal_status_count, 0)
        self.assertEqual(fake_mt5.shutdown_count, 1)


if __name__ == "__main__":
    unittest.main()
