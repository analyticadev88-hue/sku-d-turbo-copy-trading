import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from unittest.mock import patch

import bridge


BRIDGE_KEY = "test-bridge-key"
ENSURE_TERMINAL = bridge.tm.ensure_terminal


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp_dir.name) / "test.sqlite3"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

        cls.fake_running: set[str] = set()
        cls.slot_counter = 0

        def fake_assign_slot(used_folders):
            cls.slot_counter += 1
            slot = Path(cls.temp_dir.name) / f"Slot{cls.slot_counter:03d}"
            slot.mkdir(parents=True, exist_ok=True)
            (slot / "terminal64.exe").write_text("fake")
            return slot

        cls.patches = [
            patch.object(bridge, "DB_PATH", cls.db_path),
            patch.object(bridge, "BRIDGE_KEY", BRIDGE_KEY),
            patch.object(bridge, "EA_TOKEN", "test-ea-token"),
            patch.object(bridge, "ALLOWED_ORIGIN", "http://localhost:3000"),
            patch.object(bridge.tm, "assign_slot", fake_assign_slot),
            patch.object(bridge.tm, "ensure_terminal", lambda account: (True, "launched")),
            patch.object(bridge.tm, "running_logins", lambda ttl=10.0: set(cls.fake_running)),
            patch.object(bridge.tm, "cached_running_logins", lambda max_age=60.0: set(cls.fake_running)),
        ]
        for item in cls.patches:
            item.start()

    @classmethod
    def tearDownClass(cls):
        for item in cls.patches:
            item.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp_dir.cleanup()

    def request(self, path, method="GET", token=None, data=None, extra_headers=None):
        body = json.dumps(data).encode() if data is not None else None
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body:
            headers["Content-Type"] = "application/json"
        headers.update(extra_headers or {})
        req = Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with urlopen(req) as response:
                return response.status, response.read()
        except HTTPError as error:
            response = error.read()
            error.close()
            return error.code, response

    def setUp(self):
        self.fake_running.clear()
        with bridge.db_session() as db:
            db.execute("DELETE FROM orders")
            db.execute("DELETE FROM batches")
            db.execute("DELETE FROM terminal_status")
            db.execute("DELETE FROM prices")
            db.execute("DELETE FROM positions")
            db.execute("DELETE FROM closes")
            db.execute("DELETE FROM delivery_logs")
            db.execute("DELETE FROM copied_positions")
            db.execute("DELETE FROM trade_events")
            db.execute("DELETE FROM mentors")
            db.execute("DELETE FROM accounts")
            db.execute("DELETE FROM mt5_probe_balance")
        bridge._zero_since.clear()
        bridge._last_woken_login = None
        bridge._last_woken_at = 0.0
        bridge._check_failures.clear()
        bridge._next_check_at.clear()
        bridge._restart_dark_active = False
        bridge._auth_fail_log_at.clear()
        bridge._deferred_student_launches.clear()
        bridge._recent_auto_launches.clear()
        bridge._auto_launch_failures.clear()
        bridge.REQUIRE_MENTOR_READY = False
        bridge._boot_launches_complete.clear()
        with bridge._health_snapshot_lock:
            bridge._health_snapshot = None
            bridge._health_running_terminals = None
            bridge._health_duplicate_managed_slots = None
            bridge._health_terminal_scan_ok = None
            bridge._health_terminal_sampled_at = None
            bridge._health_last_process_scan = 0.0
        bridge._system_times_previous = None

    def test_database_schema_is_initialized_once_per_path(self):
        path = Path(self.temp_dir.name) / "initialized-once.sqlite3"
        with patch.object(bridge, "_initialize_db", wraps=bridge._initialize_db) as initialize:
            first = bridge.connect_db(path)
            first.close()
            second = bridge.connect_db(path)
            second.close()
        initialize.assert_called_once_with(path)

    def provision(self, login="123456", password="secret-pass", server="DerivSVG-Server-02", mentor_id="",
                  volume_multiplier=None, role=None):
        payload = {"login": login, "password": password, "server": server, "mentor_id": mentor_id}
        if volume_multiplier is not None:
            payload["volume_multiplier"] = volume_multiplier
        if role is not None:
            payload["role"] = role
        return self.request("/v1/accounts", "POST", BRIDGE_KEY, payload)

    def register_mentor(self):
        return self.request("/v1/mentors", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
        })

    def set_mentor_ready(self, *student_logins, reported_server="OtherBroker-Demo", report_status=True):
        now = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO mentors(mentor_id,mentor_name,login,server,token_hash,is_active,created_at,updated_at) "
                "VALUES('mentor-skud-01','SkudTurbo','987654','OtherBroker-Demo','',1,?,?)",
                (now, now),
            )
            db.execute(
                "INSERT INTO accounts(login,password,server,folder_path,mentor_id,role,is_active,created_at,updated_at) "
                "VALUES('987654','mentor-pass','OtherBroker-Demo','mentor-slot','mentor-skud-01','mentor',1,?,?)",
                (now, now),
            )
            for login in student_logins:
                db.execute(
                    "UPDATE accounts SET mentor_id='mentor-skud-01' WHERE login=?",
                    (login,),
                )
        self.fake_running.add("987654")
        if report_status:
            status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token", {
                "login": "987654", "connected": True, "trading_allowed": True,
                "message": "MT5 login successful", "server": reported_server,
                "balance": 500, "currency": "USD",
            })
            self.assertEqual(status, 200)

    def test_students_launch_and_restart_independently_by_default(self):
        # Mentor terminal is not running and never heartbeated.
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO mentors(mentor_id,mentor_name,login,server,token_hash,is_active,created_at,updated_at) "
                "VALUES('mentor-skud-01','SkudTurbo','987654','OtherBroker-Demo','',1,?,?)",
                (time.time(), time.time()),
            )
        with patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            status, body = self.provision(login="123456", mentor_id="mentor-skud-01")
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["launched"])
        self.assertFalse(json.loads(body).get("deferred", False))

        self.fake_running.add("123456")
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}), \
             patch.object(bridge.tm, "stop_account_terminal"), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")), \
             patch.object(bridge, "LAUNCH_VERIFY_DELAY_SEC", 0):
            status, body = self.request("/v1/accounts/123456/restart", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["launched"])

    def test_student_terminal_waits_for_running_connected_mentor_with_balance(self):
        bridge.REQUIRE_MENTOR_READY = True
        self.set_mentor_ready(report_status=False)
        with patch.object(bridge.tm, "ensure_terminal") as ensure:
            status, body = self.provision(login="123456", mentor_id="mentor-skud-01")
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["deferred"])
        ensure.assert_not_called()
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["state"], "waiting_for_mentor")
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        student = next(account for account in json.loads(body)["accounts"] if account["login"] == "123456")
        self.assertEqual(student["state"], "waiting_for_mentor")

        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "987654", "connected": True, "trading_allowed": True,
            "message": "MT5 login successful", "server": "Wrong-Demo-Server",
            "balance": 500, "currency": "USD",
        })
        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal") as ensure:
            deferred = bridge.reconcile_missing_terminals()
        self.assertEqual(deferred["deferred"], 1)
        ensure.assert_not_called()

        bridge._deferred_student_launches.clear()
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "987654", "connected": True, "trading_allowed": True,
            "message": "MT5 login successful", "server": "OtherBroker-Demo",
            "balance": 500, "currency": "USD",
        })
        self.assertTrue(bridge._deferred_student_launches.is_set())
        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            recovered = bridge.reconcile_missing_terminals()
        self.assertEqual(recovered["launch_requested"], 1)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0]["login"], "123456")

    def test_student_restart_is_rejected_without_stopping_it_when_mentor_is_offline(self):
        bridge.REQUIRE_MENTOR_READY = True
        self.set_mentor_ready(report_status=False)
        self.provision(login="123456", mentor_id="mentor-skud-01")
        self.fake_running.add("123456")
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal") as ensure:
            status, body = self.request("/v1/accounts/123456/restart", "POST", BRIDGE_KEY)
        self.assertEqual(status, 503)
        self.assertIn("fresh EA heartbeat", json.loads(body)["error"])
        stop.assert_not_called()
        ensure.assert_not_called()
        self.assertTrue(bridge._deferred_student_launches.is_set())

    def test_force_refresh_preserves_running_students_when_mentor_is_unready(self):
        bridge.REQUIRE_MENTOR_READY = True
        self.set_mentor_ready(report_status=False)
        self.provision(login="123456", mentor_id="mentor-skud-01")
        mentor_folder = self._folder_of("987654")["folder_path"]
        student_folder = self._folder_of("123456")["folder_path"]
        with patch.object(bridge.tm, "running_logins", return_value={"987654", "123456"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop:
            bridge.reconcile_on_boot(force_refresh=True)
        stop.assert_called_once_with(mentor_folder)
        self.assertNotEqual(mentor_folder, student_folder)

    def mentor_event(self, event_id="123456789", event_type="open", symbol="EURUSD", position_id="123456789"):
        return self.request("/v1/mentor/events", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
            "event_id": event_id, "position_id": position_id,
            "event_type": event_type, "symbol": symbol, "side": "buy", "volume": 0.1,
        })

    def test_auth_required_and_batch_multiplicity_preserved(self):
        self.provision()
        order = {"symbol": "EURUSD", "order_type": "SELL_STOP", "volume": 0.1,
                 "entry_price": 1.075, "tp_enabled": True, "tp_distance": 0.002}
        self.assertEqual(self.request("/v1/orders", "POST", data={"login": "123456", "orders": [order]})[0], 401)
        self.assertEqual(self.request("/v1/orders", "POST", "wrong-key",
                                      {"login": "123456", "orders": [order]},
                                      {"Idempotency-Key": "wrong-key-01"})[0], 401)
        status, body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                    {"login": "123456", "orders": [order, order]},
                                    {"Idempotency-Key": "batch-duplicate-01"})
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["count"], 2)
        replay_status, replay = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                             {"login": "123456", "orders": [order, order]},
                                             {"Idempotency-Key": "batch-duplicate-01"})
        self.assertEqual(replay_status, 200)
        self.assertTrue(json.loads(replay)["replayed"])
        self.assertEqual(json.loads(replay)["orders"], json.loads(body)["orders"])

    def test_mt5_symbol_case_is_preserved_in_commands(self):
        self.provision()
        status, body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                    {"login": "123456", "orders": [{
                                        "symbol": "Boom 1000 Index", "order_type": "MARKET_BUY", "volume": 0.1,
                                    }]},
                                    {"Idempotency-Key": "preserve-symbol-case-01"})
        self.assertEqual(status, 202, body)
        status, command = self.request("/v1/commands/next?login=123456", token="test-ea-token")
        self.assertEqual(status, 200)
        self.assertEqual(command.decode().split("|")[1], "Boom 1000 Index")

    def test_ea_poll_claims_each_order_and_records_result(self):
        self.provision()
        order = {"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                 "entry_price": 1.09, "tp_enabled": False, "tp_distance": 0}
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [order]},
                                       {"Idempotency-Key": "single-order-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        status, command = self.request("/v1/commands/next?login=123456", token="test-ea-token")
        self.assertEqual(status, 200)
        self.assertEqual(command.decode().split("|")[:3], [order_id, "EURUSD", "BUY_STOP"])
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 204)
        status, _ = self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                 {"status": "placed", "ticket": "98765", "message": "Placed"})
        self.assertEqual(status, 200)
        retry_status, retry_body = self.request(
            f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
            {"status": "placed", "ticket": "98765", "message": "Placed"}
        )
        self.assertEqual(retry_status, 200)
        self.assertTrue(json.loads(retry_body)["replayed"])
        lookup_status, lookup_body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(lookup_status, 200)
        self.assertEqual(json.loads(lookup_body)["ticket"], "98765")

    def test_push_settings_env_wins_then_falls_back_to_config_file(self):
        env = {key: value for key, value in os.environ.items()
               if key not in {"SKUD_PUSH_URL", "SKUD_PUSH_SECRET"}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "push-notify.json"
            path.write_text(json.dumps(
                {"url": "https://www.skudturbo.com/api/push/trade", "secret": "file-secret"}))
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(bridge._load_push_settings(path),
                                 ("https://www.skudturbo.com/api/push/trade", "file-secret"))
                self.assertEqual(bridge._load_push_settings(Path(folder) / "missing.json"), ("", ""))
            with patch.dict(os.environ, {**env, "SKUD_PUSH_URL": "https://env.example.com",
                                         "SKUD_PUSH_SECRET": "env-secret"}, clear=True):
                self.assertEqual(bridge._load_push_settings(path),
                                 ("https://env.example.com", "env-secret"))

    def test_placed_result_triggers_trade_push_once_and_rejection_does_not(self):
        self.provision()
        order = {"symbol": "Volatility 10 (1s) Index", "order_type": "MARKET_SELL", "volume": 0.5,
                 "entry_price": 0, "tp_enabled": False, "tp_distance": 0}
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [order]},
                                       {"Idempotency-Key": "push-placed-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)
        with patch.object(bridge, "_post_push_notification") as push:
            status, _ = self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                     {"status": "placed", "ticket": "98765", "message": "Placed"})
            self.assertEqual(status, 200)
            push.assert_called_once()
            payload = push.call_args[0][0]
            self.assertEqual(payload["login"], "123456")
            self.assertEqual(payload["symbol"], "Volatility 10 (1s) Index")
            self.assertEqual(payload["side"], "sell")
            self.assertEqual(payload["volume"], 0.5)
        with patch.object(bridge, "_post_push_notification") as push:
            status, body = self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                        {"status": "placed", "ticket": "98765", "message": "Placed"})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["replayed"])
            push.assert_not_called()
        _, rejected_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                        {"login": "123456", "orders": [order]},
                                        {"Idempotency-Key": "push-rejected-01"})
        rejected_id = json.loads(rejected_body)["orders"][0]["id"]
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)
        with patch.object(bridge, "_post_push_notification") as push:
            status, _ = self.request(f"/v1/commands/{rejected_id}/result", "POST", "test-ea-token",
                                     {"status": "rejected", "ticket": "", "message": "No money"})
            self.assertEqual(status, 200)
            push.assert_not_called()

    def test_ea_rejection_reason_is_returned_to_client(self):
        self.provision()
        order = {"symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                 "entry_price": 0, "tp_enabled": False, "tp_distance": 0}
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [order]},
                                       {"Idempotency-Key": "rejected-order-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)
        reason = "Volume must be 0.2 lots or a multiple of 0.2."
        status, _ = self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                 {"status": "rejected", "ticket": "", "message": reason})
        self.assertEqual(status, 200)
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["result_message"], reason)

    def test_orders_are_routed_per_login(self):
        self.provision(login="123456")
        self.provision(login="654321")
        order = {"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                 "entry_price": 1.09, "tp_enabled": False, "tp_distance": 0}
        self.request("/v1/orders", "POST", BRIDGE_KEY,
                     {"login": "123456", "orders": [order]}, {"Idempotency-Key": "route-01"})
        # The other account's EA must not claim this command.
        self.assertEqual(self.request("/v1/commands/next?login=654321", token="test-ea-token")[0], 204)
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)

    def test_stale_queued_order_expires_instead_of_executing(self):
        self.provision()
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [{
                                           "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                                       }]},
                                       {"Idempotency-Key": "stale-order-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        with bridge.db_session() as db:
            db.execute("UPDATE orders SET created_at=? WHERE id=?",
                       (time.time() - bridge.ORDER_TTL_SECONDS - 5, order_id))
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 204)
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["status"], "failed")
        self.assertIn("expired", result["result_message"].lower())

    def test_orphaned_claimed_order_is_failed_not_reexecuted(self):
        self.provision()
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [{
                                           "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                                       }]},
                                       {"Idempotency-Key": "orphan-claim-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        # The EA claims the order, then its terminal dies before reporting.
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)
        with bridge.db_session() as db:
            db.execute("UPDATE orders SET updated_at=? WHERE id=?",
                       (time.time() - bridge.CLAIM_TIMEOUT_SECONDS - 5, order_id))
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 204)
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "failed")

    def test_orphaned_claimed_close_is_requeued(self):
        self.provision()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO closes(id,login,ticket,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                ("close-orphan-01", "123456", "98765", "claimed",
                 time.time() - bridge.CLAIM_TIMEOUT_SECONDS - 5,
                 time.time() - bridge.CLAIM_TIMEOUT_SECONDS - 5),
            )
        status, command = self.request("/v1/closes/next?login=123456", token="test-ea-token")
        self.assertEqual(status, 200)
        self.assertTrue(command.decode().startswith("close-orphan-01|98765|"))

    def _folder_of(self, login):
        with bridge.db_session() as db:
            row = db.execute(
                "SELECT folder_path,is_active FROM accounts WHERE login=?", (login,)
            ).fetchone()
        return dict(row) if row else None

    def _reuse_aware_assign(self, slots):
        def assign(used_folders):
            used = {bridge.tm.normalize_folder(u) for u in used_folders}
            for slot in slots:
                if bridge.tm.normalize_folder(str(slot)) not in used:
                    return slot
            slot = Path(self.temp_dir.name) / f"ReuseSlot{len(slots):03d}"
            slot.mkdir(parents=True, exist_ok=True)
            (slot / "terminal64.exe").write_text("fake")
            slots.append(slot)
            return slot
        return assign

    def test_deactivated_accounts_slot_is_reused_by_new_login(self):
        slots = []
        with patch.object(bridge.tm, "assign_slot", self._reuse_aware_assign(slots)), \
             patch.object(bridge.tm, "stop_account_terminal", lambda folder, timeout_sec=15: None), \
             patch.object(bridge.tm, "clear_account_charts", lambda folder: None):
            self.provision(login="111111")
            first = self._folder_of("111111")["folder_path"]
            self.assertEqual(self.request("/v1/accounts/111111/deactivate", "POST", BRIDGE_KEY)[0], 200)
            self.provision(login="222222")
            second = self._folder_of("222222")["folder_path"]
        self.assertEqual(first, second)

    def test_reenrolling_login_never_shares_a_recycled_slot(self):
        slots = []
        with patch.object(bridge.tm, "assign_slot", self._reuse_aware_assign(slots)), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "clear_account_charts", lambda folder: None):
            self.provision(login="111111")
            first = self._folder_of("111111")["folder_path"]
            self.assertEqual(self.request("/v1/accounts/111111/deactivate", "POST", BRIDGE_KEY)[0], 200)
            self.provision(login="222222")
            self.assertEqual(self._folder_of("222222")["folder_path"], first)
            self.set_mentor_ready("111111", "222222")
            # 111111 reconnects while its old slot belongs to active 222222.
            self.provision(login="111111")
            reenrolled = self._folder_of("111111")
        self.assertNotEqual(reenrolled["folder_path"], first)
        self.assertEqual(reenrolled["is_active"], 1)
        # Only the deactivate may stop that terminal, never the re-enroll.
        self.assertEqual(stop.call_count, 1)

    def test_risk_endpoint_updates_settings(self):
        self.provision(login="123456")
        status, body = self.request("/v1/accounts/123456/risk", "POST", BRIDGE_KEY,
                                    {"volume_multiplier": 0.5, "max_positions": 3})
        self.assertEqual(status, 200, body)
        result = json.loads(body)
        self.assertEqual(result["volume_multiplier"], 0.5)
        self.assertEqual(result["max_positions"], 3)
        _, accounts_body = self.request("/v1/accounts", token=BRIDGE_KEY)
        account = next(a for a in json.loads(accounts_body)["accounts"] if a["login"] == "123456")
        self.assertEqual(account["volume_multiplier"], 0.5)
        self.assertEqual(account["max_positions"], 3)

    def test_risk_endpoint_validates_and_requires_auth(self):
        self.provision(login="123456")
        self.assertEqual(self.request("/v1/accounts/123456/risk", "POST", BRIDGE_KEY,
                                      {"volume_multiplier": 0, "max_positions": 1})[0], 400)
        self.assertEqual(self.request("/v1/accounts/123456/risk", "POST", BRIDGE_KEY,
                                      {"volume_multiplier": 1, "max_positions": 99})[0], 400)
        self.assertEqual(self.request("/v1/accounts/999999/risk", "POST", BRIDGE_KEY,
                                      {"volume_multiplier": 1, "max_positions": 1})[0], 404)
        self.assertEqual(self.request("/v1/accounts/123456/risk", "POST",
                                      data={"volume_multiplier": 1, "max_positions": 1})[0], 401)

    def test_max_positions_cap_skips_new_copies(self):
        self.provision(login="123456")
        self.request("/v1/accounts/123456/risk", "POST", BRIDGE_KEY,
                     {"volume_multiplier": 1, "max_positions": 1})
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO positions(login,ticket,symbol,pos_type,volume,updated_at) VALUES(?,?,?,?,?,?)",
                ("123456", "555", "EURUSD", "buy", 0.1, time.time()),
            )
        _, created = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                  {"login": "123456", "orders": [{
                                      "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                                  }]},
                                  {"Idempotency-Key": "risk-cap-01"})
        order_id = json.loads(created)["orders"][0]["id"]
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 204)
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Risk limit", result["result_message"])

    def test_max_positions_below_cap_still_serves(self):
        self.provision(login="123456")
        self.request("/v1/accounts/123456/risk", "POST", BRIDGE_KEY,
                     {"volume_multiplier": 1, "max_positions": 2})
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO positions(login,ticket,symbol,pos_type,volume,updated_at) VALUES(?,?,?,?,?,?)",
                ("123456", "555", "EURUSD", "buy", 0.1, time.time()),
            )
        self.request("/v1/orders", "POST", BRIDGE_KEY,
                     {"login": "123456", "orders": [{
                         "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                     }]},
                     {"Idempotency-Key": "risk-under-01"})
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)

    def test_unknown_or_inactive_login_is_rejected(self):
        self.assertEqual(self.request("/v1/commands/next?login=999999", token="test-ea-token")[0], 403)
        order = {"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                 "entry_price": 1.09, "tp_enabled": False, "tp_distance": 0}
        self.assertEqual(self.request("/v1/orders", "POST", BRIDGE_KEY,
                                      {"login": "999999", "orders": [order]},
                                      {"Idempotency-Key": "unknown-login-01"})[0], 409)
        self.provision(login="555555")
        self.request("/v1/accounts/555555/deactivate", "POST", BRIDGE_KEY)
        self.assertEqual(self.request("/v1/commands/next?login=555555", token="test-ea-token")[0], 403)
        self.assertEqual(self.request("/v1/orders", "POST", BRIDGE_KEY,
                                      {"login": "555555", "orders": [order]},
                                      {"Idempotency-Key": "inactive-login-01"})[0], 409)

    def test_deactivate_stops_terminal_before_marking_account_inactive(self):
        self.provision()
        with bridge.db_session() as db:
            folder_path = db.execute("SELECT folder_path FROM accounts WHERE login='123456'").fetchone()["folder_path"]
        with patch.object(bridge.tm, "stop_account_terminal") as stop_terminal:
            status, body = self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200)
        stop_terminal.assert_called_once_with(folder_path)
        self.assertTrue(json.loads(body)["terminal_stopped"])
        status, accounts_body = self.request("/v1/accounts", token=BRIDGE_KEY)
        account = json.loads(accounts_body)["accounts"][0]
        self.assertFalse(account["is_active"])

    def test_repeated_deactivate_does_not_stop_terminal_twice(self):
        self.provision()
        with patch.object(bridge.tm, "stop_account_terminal") as stop_terminal, \
                patch.object(bridge.tm, "clear_account_charts") as clear_charts:
            first_status, first_body = self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)
            second_status, second_body = self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)

        self.assertEqual(first_status, 200)
        self.assertTrue(json.loads(first_body)["terminal_stopped"])
        self.assertEqual(second_status, 200)
        second_response = json.loads(second_body)
        self.assertFalse(second_response["terminal_stopped"])
        self.assertTrue(second_response["already_deactivated"])
        stop_terminal.assert_called_once()
        clear_charts.assert_called_once()

    def test_concurrent_deactivate_stops_terminal_once(self):
        self.provision()
        stop_started = threading.Event()
        release_stop = threading.Event()
        second_lock_requested = threading.Event()
        second_stop_started = threading.Event()
        lock_call_count = 0
        stop_call_count = 0
        count_lock = threading.Lock()
        responses = []
        original_lock = bridge._deactivation_lock

        def tracked_lock(login):
            nonlocal lock_call_count
            with count_lock:
                lock_call_count += 1
                if lock_call_count == 2:
                    second_lock_requested.set()
            return original_lock(login)

        def stop_terminal(_folder_path):
            nonlocal stop_call_count
            with count_lock:
                stop_call_count += 1
                call_number = stop_call_count
                if call_number == 1:
                    stop_started.set()
                else:
                    second_stop_started.set()
            if call_number == 1:
                release_stop.wait(timeout=5)

        def deactivate():
            responses.append(self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)[0])

        first_request = threading.Thread(target=deactivate)
        second_request = threading.Thread(target=deactivate)
        with patch.object(bridge, "_deactivation_lock", side_effect=tracked_lock), \
                patch.object(bridge.tm, "stop_account_terminal", side_effect=stop_terminal), \
                patch.object(bridge.tm, "clear_account_charts"):
            first_request.start()
            self.assertTrue(stop_started.wait(timeout=2))
            try:
                second_request.start()
                self.assertTrue(second_lock_requested.wait(timeout=2))
                self.assertFalse(second_stop_started.wait(timeout=0.1))
            finally:
                release_stop.set()
                first_request.join(timeout=3)
                second_request.join(timeout=3)

        self.assertFalse(first_request.is_alive())
        self.assertFalse(second_request.is_alive())
        self.assertCountEqual(responses, [200, 200])
        self.assertEqual(stop_call_count, 1)

    def test_deactivate_does_not_mark_account_inactive_if_terminal_wont_stop(self):
        self.provision()
        with patch.object(bridge.tm, "stop_account_terminal", side_effect=RuntimeError("still running")):
            status, body = self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)
        self.assertEqual(status, 503)
        self.assertIn("still running", json.loads(body)["error"])
        with bridge.db_session() as db:
            account = db.execute("SELECT is_active FROM accounts WHERE login='123456'").fetchone()
        self.assertTrue(account["is_active"])

    def test_polling_does_not_claim_broker_is_connected(self):
        self.provision()
        status, _ = self.request("/v1/commands/next?login=123456", token="test-ea-token")
        self.assertEqual(status, 204)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["terminal_connected"])

    def test_force_refresh_stops_managed_terminals_before_reconcile(self):
        self.provision()
        self.set_mentor_ready("123456")
        mentor_folder = self._folder_of("987654")["folder_path"]
        with patch.object(bridge.tm, "stop_account_terminal") as stop_account, \
             patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            bridge.reconcile_on_boot(force_refresh=True)
        stop_account.assert_called_once_with(mentor_folder)
        ensure.assert_called_once()

    def test_reconcile_and_batches_launch_active_mentor_before_students(self):
        self.provision(login="111111")
        self.provision(login="222222")
        self.set_mentor_ready("111111", "222222")
        with patch.dict(os.environ, {"SKUD_BOOT_ORDER": "desc"}), \
             patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            reconciled = bridge.reconcile_missing_terminals()
            batched = bridge.launch_missing_batch(1)

        self.assertEqual(reconciled["results"][0]["login"], "987654")
        self.assertEqual(ensure.call_args_list[0].args[0]["login"], "222222")
        self.assertEqual(batched["results"][0]["login"], "987654")

    def test_bridge_boot_marks_heartbeat_disconnected_without_changing_last_seen(self):
        self.provision()
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "message": "MT5 login successful", "server": "DerivSVG-Server-02",
            "balance": 500, "currency": "USD", "margin_mode": "hedging",
        })
        with bridge.db_session() as db:
            previous = db.execute(
                "SELECT last_seen FROM terminal_status WHERE login='123456'"
            ).fetchone()["last_seen"]

        bridge.reset_terminal_statuses_on_boot()

        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertFalse(payload["terminal_connected"])
        self.assertTrue(payload["last_ea_connected"])
        self.assertEqual(payload["state"], "heartbeat_delayed")
        self.assertEqual(payload["last_seen"], previous)
        with bridge.db_session() as db:
            row = db.execute(
                "SELECT connected,trading_allowed,last_ea_connected,message,last_seen "
                "FROM terminal_status WHERE login='123456'"
            ).fetchone()
        self.assertFalse(row["connected"])
        self.assertFalse(row["trading_allowed"])
        self.assertTrue(row["last_ea_connected"])
        self.assertEqual(row["last_seen"], previous)
        self.assertIn("waiting for a fresh EA heartbeat", row["message"])

    def test_manual_reconcile_only_launches_missing_active_accounts(self):
        self.provision("123456")
        self.provision("654321")
        self.provision("777777")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET is_active=0 WHERE login='777777'")

        self.set_mentor_ready("123456", "654321")
        with patch.object(bridge.tm, "running_logins", return_value={"123456", "987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            status, body = self.request("/v1/terminals/reconcile", "POST", BRIDGE_KEY)

        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result["active_accounts"], 3)
        self.assertEqual(result["already_running"], 2)
        self.assertEqual(result["launch_requested"], 1)
        self.assertEqual(result["failed"], 0)
        self.assertEqual([item["login"] for item in result["results"]], ["987654", "123456", "654321"])
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0]["login"], "654321")

    def test_manual_reconcile_launches_newest_first_when_boot_order_desc(self):
        self.provision("123456")
        self.provision("654321")
        self.set_mentor_ready("123456", "654321")

        with patch.dict(os.environ, {"SKUD_BOOT_ORDER": "desc"}), \
             patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            status, body = self.request("/v1/terminals/reconcile", "POST", BRIDGE_KEY)

        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual([item["login"] for item in result["results"]], ["987654", "654321", "123456"])

    def test_manual_reconcile_requires_bridge_authentication(self):
        with patch.object(bridge.tm, "ensure_terminal") as ensure:
            status, _body = self.request("/v1/terminals/reconcile", "POST")
        self.assertEqual(status, 401)
        ensure.assert_not_called()

    def test_manual_reconcile_fails_closed_when_process_scan_fails(self):
        self.provision()
        with patch.object(bridge.tm, "running_logins", side_effect=RuntimeError("PowerShell unavailable")), \
             patch.object(bridge.tm, "ensure_terminal") as ensure:
            status, body = self.request("/v1/terminals/reconcile", "POST", BRIDGE_KEY)
        self.assertEqual(status, 503)
        self.assertIn("PowerShell unavailable", json.loads(body)["error"])
        ensure.assert_not_called()

    def test_fresh_account_report_bypasses_process_cache(self):
        self.provision()
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}) as running:
            status, body = self.request("/v1/accounts?fresh=1", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["accounts"][0]["terminal_running"])
        running.assert_called_once_with(ttl=0)

    def test_accounts_expose_mt5_checker_confirmation_without_ea_heartbeat(self):
        self.provision()
        checked_at = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO mt5_probe_balance(login,balance,currency,server,checked_at) "
                "VALUES('123456',125.5,'USD','DerivSVG-Server-02',?)",
                (checked_at,),
            )
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}):
            status, body = self.request("/v1/accounts", token=BRIDGE_KEY)

        account = json.loads(body)["accounts"][0]
        self.assertEqual(status, 200)
        self.assertTrue(account["mt5_login_confirmed"])
        self.assertTrue(account["probe_confirmed"])
        self.assertFalse(account["ea_connected"])
        self.assertFalse(account["copying_ready"])
        self.assertEqual(account["balance"], 125.5)
        self.assertEqual(account["balance_source"], "mt5_probe")
        self.assertEqual(account["state"], "copier_delayed")
        self.assertIn("Copying is not confirmed", account["message"])

    def test_never_heartbeating_stopped_account_explains_probe_cannot_confirm(self):
        self.provision()
        with patch.object(bridge.tm, "running_logins", return_value=set()):
            status, body = self.request("/v1/accounts", token=BRIDGE_KEY)

        account = json.loads(body)["accounts"][0]
        self.assertEqual(status, 200)
        self.assertEqual(account["state"], "terminal_not_running")
        self.assertFalse(account["mt5_login_confirmed"])
        self.assertFalse(account["probe_confirmed"])
        self.assertIsNone(account["balance"])
        self.assertIn("checker cannot verify", account["message"])

    def test_start_reconciliation_in_background_uses_daemon_worker(self):
        with patch.object(bridge, "reconcile_on_boot") as reconcile:
            worker = bridge.start_reconciliation_in_background(force_refresh=True)
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertTrue(worker.daemon)
        reconcile.assert_called_once_with(force_refresh=True)

    def test_http_access_logs_suppress_success_and_report_errors(self):
        handler = object.__new__(bridge.BridgeHandler)
        handler.client_address = ("127.0.0.1", 12345)
        with patch.dict(bridge.os.environ, {"SKUD_HTTP_ACCESS_LOG": "0"}):
            with self.assertLogs("skud.bridge", level="WARNING") as captured:
                handler.log_message('"%s" %s %s', "GET /v1/commands/next HTTP/1.1", "204", "-")
                handler.log_message('"%s" %s %s', "GET /v1/status HTTP/1.1", "401", "-")

        self.assertEqual(len(captured.records), 1)
        self.assertIn("401", captured.output[0])

    def test_chart_token_sync_rewrites_utf16_and_utf8_bom_profiles(self):
        token = "replacement-bridge-token"
        with patch.dict(bridge.os.environ, {"SKUD_EA_TOKEN": token}):
            for encoding in ("utf-16", "utf-8-sig"):
                chart = Path(self.temp_dir.name) / f"profile-{encoding}.chr"
                chart.write_text("[Experts]\r\nEaToken=old-token\r\nOther=keep\r\n", encoding=encoding)
                bridge.tm.sync_chart_token(chart)
                text = chart.read_text(encoding=encoding)
                self.assertIn(f"EaToken={token}", text)
                self.assertIn("Other=keep", text)

    def test_explicit_ea_heartbeat_marks_matching_login_connected(self):
        self.provision()
        self.set_mentor_ready("123456")
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token",
                                 {"login": "123456", "connected": True, "message": "MT5 login successful",
                                  "server": "DerivSVG-Server-02"})
        self.assertEqual(status, 200)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["terminal_connected"])
        self.request("/v1/terminal/status", "POST", "test-ea-token",
                 {"login": "123456", "connected": True, "message": "MT5 login successful",
                  "server": "Wrong-Demo"})
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["terminal_connected"])
        self.assertIn("expected DerivSVG-Server-02", json.loads(body)["message"])
        # Heartbeats from unregistered logins are refused.
        self.assertEqual(self.request("/v1/terminal/status", "POST", "test-ea-token",
                                      {"login": "424242", "connected": True})[0], 403)

    def test_ea_heartbeat_reports_live_balance_and_currency(self):
        self.provision()
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token",
                                 {"login": "123456", "connected": True, "message": "MT5 login successful",
                                  "server": "DerivSVG-Server-02", "balance": 5423.75, "currency": "USD"})
        self.assertEqual(status, 200)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["balance"], 5423.75)
        self.assertEqual(payload["currency"], "USD")
        self.assertIsNotNone(payload["balance_updated_at"])
        self.assertEqual(payload["state"], "mode_unknown")
        self.assertIsNone(payload["copying_ready"])
        self.assertIn("does not report account mode", payload["message"])

    def test_account_list_exposes_client_monitoring_status_without_unconfirmed_balance(self):
        self.provision()
        self.set_mentor_ready("123456")
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        account = json.loads(body)["accounts"][0]
        self.assertEqual(account["state"], "starting")
        self.assertIsNone(account["balance"])

        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "server": "DerivSVG-Server-02",
            "balance": 5423.75, "currency": "USD",
        })
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        account = json.loads(body)["accounts"][0]
        self.assertEqual(account["state"], "mode_unknown")
        self.assertTrue(account["ea_connected"])
        self.assertEqual(account["balance"], 5423.75)
        self.assertIsNotNone(account["balance_updated_at"])

    def test_disconnected_heartbeat_preserves_last_confirmed_balance(self):
        self.provision()
        self.set_mentor_ready("123456")
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "server": "DerivSVG-Server-02", "margin_mode": "hedging",
            "balance": 5423.75, "currency": "USD",
        })
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": False, "trading_allowed": False,
            "server": "DerivSVG-Server-02", "balance": 0, "currency": "",
        })
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "disconnected")
        self.assertFalse(payload["last_ea_connected"])
        self.assertEqual(payload["balance"], 5423.75)
        self.assertEqual(payload["currency"], "USD")
        self.assertIsNotNone(payload["balance_updated_at"])

    def test_fresh_probe_confirms_login_and_balance_but_not_copying(self):
        self.provision()
        now = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_seen,message,server,"
                "balance,balance_updated_at,currency,margin_mode) VALUES(?,0,0,1,?,'',?,100,?,'USD','hedging')",
                ("123456", now - 120, "DerivSVG-Server-02", now - 120),
            )
            db.execute(
                "INSERT INTO mt5_probe_balance(login,balance,currency,server,checked_at) VALUES(?,?,?,?,?)",
                ("123456", 444.25, "USD", "DerivSVG-Server-02", now),
            )

        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["mt5_login_confirmed"])
        self.assertFalse(payload["terminal_connected"])
        self.assertFalse(payload["copying_ready"])
        self.assertEqual(payload["state"], "copier_delayed")
        self.assertEqual(payload["balance"], 444.25)
        self.assertEqual(payload["balance_source"], "mt5_probe")
        self.assertEqual(payload["balance_updated_at"], now)
        self.assertIn("Copying is not confirmed", payload["message"])

    def test_stale_positive_ea_heartbeat_preserves_connection_until_explicit_disconnect(self):
        self.provision()
        now = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_ea_connected,"
                "last_seen,message,server,balance,balance_updated_at,currency,margin_mode) "
                "VALUES(?,0,0,1,1,?,'Bridge restarted; waiting for a fresh EA heartbeat.',?,100,?,'USD','hedging')",
                ("123456", now - 120, "DerivSVG-Server-02", now - 120),
            )

        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertFalse(payload["terminal_connected"])
        self.assertTrue(payload["last_ea_connected"])
        self.assertEqual(payload["state"], "heartbeat_delayed")
        self.assertEqual(payload["balance"], 100)

        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "server": "DerivSVG-Server-02",
        })
        self.assertEqual(status, 400)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertTrue(json.loads(body)["last_ea_connected"])

        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": False, "server": "DerivSVG-Server-02",
        })
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertFalse(payload["last_ea_connected"])
        self.assertEqual(payload["state"], "disconnected")

    def test_stale_probe_does_not_override_last_known_ea_balance(self):
        self.provision()
        now = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_seen,message,server,"
                "balance,balance_updated_at,currency,margin_mode) VALUES(?,0,0,1,?,'',?,100,?,'USD','hedging')",
                ("123456", now - 600, "DerivSVG-Server-02", now - 600),
            )
            db.execute(
                "INSERT INTO mt5_probe_balance(login,balance,currency,server,checked_at) VALUES(?,?,?,?,?)",
                ("123456", 444.25, "USD", "DerivSVG-Server-02", now - bridge.PROBE_FRESH_SEC - 1),
            )

        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertFalse(payload["mt5_login_confirmed"])
        self.assertEqual(payload["state"], "disconnected")
        self.assertEqual(payload["balance"], 100)
        self.assertEqual(payload["balance_source"], "ea")

    def test_metrics_endpoint_returns_cached_snapshot_only_to_authenticated_clients(self):
        snapshot = {"sampled_at": time.time(), "host": {"cpu_percent": 12.5}, "terminals": {}}
        with bridge._health_snapshot_lock:
            bridge._health_snapshot = snapshot
        with patch.object(bridge.tm, "running_logins", side_effect=AssertionError("request must not scan processes")):
            self.assertEqual(self.request("/v1/metrics", token="wrong-key")[0], 401)
            status, body = self.request("/v1/metrics", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), snapshot)

    def test_client_status_does_not_scan_terminal_processes_synchronously(self):
        self.provision()
        with patch.object(bridge.tm, "cached_running_logins", return_value=None), \
             patch.object(bridge.tm, "running_logins", side_effect=AssertionError("request must not scan processes")):
            status, _ = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)

    def test_health_snapshot_separates_fresh_stale_and_copy_ready_accounts(self):
        self.provision(login="123456")
        self.provision(login="234567")
        self.provision(login="345678")
        now = time.time()
        with bridge.db_session() as db:
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_seen,server,"
                "balance,currency,margin_mode) VALUES('123456',1,1,1,?,'DerivSVG-Server-02',100,'USD','hedging')",
                (now,),
            )
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_seen,server,"
                "balance,currency,margin_mode) VALUES('234567',0,0,1,?,'DerivSVG-Server-02',100,'USD','hedging')",
                (now,),
            )
            db.execute(
                "INSERT INTO terminal_status(login,connected,trading_allowed,ever_connected,last_seen,server,"
                "balance,currency,margin_mode) VALUES('345678',1,1,1,?,'DerivSVG-Server-02',100,'USD','hedging')",
                (now - 600,),
            )
        slots_root = Path(self.temp_dir.name) / "terminals"
        slot_a = slots_root / "Slot001"
        slot_b = slots_root / "Slot002"
        other_terminal = Path(self.temp_dir.name) / "master"
        with patch.object(bridge.tm, "TERMINALS_DIR", slots_root), \
             patch.object(bridge.tm, "running_terminal_details", return_value=[
                 ("123456", bridge.tm.normalize_folder(str(slot_a))),
                 ("123456", bridge.tm.normalize_folder(str(slot_b))),
                 ("987654", bridge.tm.normalize_folder(str(other_terminal))),
             ]):
            snapshot = bridge._collect_health_snapshot()
        self.assertEqual(snapshot["terminals"]["ea_connected_accounts"], 1)
        self.assertEqual(snapshot["terminals"]["copying_ready_accounts"], 1)
        self.assertEqual(snapshot["terminals"]["ea_stale_accounts"], 1)
        self.assertEqual(snapshot["terminals"]["ea_reported_disconnected_accounts"], 1)
        self.assertEqual(snapshot["terminals"]["running_terminals"], 3)
        self.assertEqual(snapshot["terminals"]["duplicate_managed_login_slots"], 1)

    def test_netting_account_is_connected_but_not_copy_ready(self):
        self.provision()
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "server": "DerivSVG-Server-02", "margin_mode": "netting",
            "balance": 1000, "currency": "USD",
        })
        self.assertEqual(status, 200)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["terminal_connected"])
        self.assertFalse(payload["copying_ready"])
        self.assertEqual(payload["state"], "mode_unsupported")
        self.assertIn("hedging account", payload["message"])

    def test_known_netting_followers_are_skipped_when_copy_event_is_queued(self):
        self.provision(mentor_id="mentor-skud-01")
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "server": "DerivSVG-Server-02", "margin_mode": "netting",
        })
        status, body = self.mentor_event()
        payload = json.loads(body)
        self.assertEqual(status, 202)
        self.assertEqual(payload["queued"], 0)
        self.assertEqual(payload["skipped_unsupported_mode"], 1)

    def test_queued_copy_order_is_failed_if_account_reports_netting(self):
        self.provision(mentor_id="mentor-skud-01")
        status, body = self.mentor_event()
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)
        with bridge.db_session() as db:
            order_id = db.execute(
                "SELECT id FROM orders WHERE login='123456' AND mentor_id='mentor-skud-01'"
            ).fetchone()["id"]
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "server": "DerivSVG-Server-02", "margin_mode": "netting",
        })
        status, _ = self.request("/v1/commands/next?login=123456", token="test-ea-token")
        self.assertEqual(status, 204)
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        order = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(order["status"], "failed")
        self.assertIn("hedging account", order["result_message"])

    def test_legacy_terminal_status_schema_is_migrated(self):
        path = Path(self.temp_dir.name) / "legacy.sqlite3"
        db = sqlite3.connect(path)
        try:
            db.execute(
                "CREATE TABLE terminal_status(login TEXT PRIMARY KEY,connected INTEGER NOT NULL,"
                "last_seen REAL NOT NULL,message TEXT NOT NULL DEFAULT '')"
            )
            db.execute(
                "INSERT INTO terminal_status(login,connected,last_seen,message) "
                "VALUES('123456',1,10,'legacy heartbeat')"
            )
            db.commit()
        finally:
            db.close()
        db = bridge.connect_db(path)
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(terminal_status)")}
            row = db.execute(
                "SELECT trading_allowed,ever_connected,margin_mode FROM terminal_status WHERE login='123456'"
            ).fetchone()
        finally:
            db.close()
        self.assertTrue({
            "trading_allowed", "ever_connected", "server", "balance", "balance_updated_at",
            "currency", "margin_mode",
        } <= columns)
        self.assertEqual(row["trading_allowed"], 0)
        self.assertEqual(row["ever_connected"], 1)
        self.assertEqual(row["margin_mode"], "")

    def test_unconfirmed_login_has_actionable_status(self):
        self.provision()
        self.set_mentor_ready("123456")
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": False, "trading_allowed": False,
            "server": "DerivSVG-Server-02",
            "message": "MT5 has not confirmed the broker login. Check the login, trading password, and server.",
        })
        self.assertEqual(status, 200)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"], "login_unverified")
        self.assertIn("trading password", payload["message"])

    def test_connected_hedging_account_with_trading_disabled_is_not_copy_ready(self):
        self.provision()
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": False,
            "server": "DerivSVG-Server-02", "margin_mode": "hedging",
        })
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(payload["terminal_connected"])
        self.assertEqual(payload["state"], "trading_disabled")
        self.assertFalse(payload["copying_ready"])

    def test_provision_registers_account_and_hides_password(self):
        self.fake_running.add("123456")
        status, body = self.provision(password="top-secret")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["login"], "123456")
        self.assertTrue(payload["folder_path"])
        self.assertNotIn("top-secret", body.decode())
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        account = json.loads(body)["accounts"][0]
        self.assertEqual(account["login"], "123456")
        self.assertEqual(account["server"], "DerivSVG-Server-02")
        self.assertTrue(account["terminal_running"])
        self.assertNotIn("top-secret", body.decode())

    def test_validate_mentor_trade_event(self):
        event = {
            "mentor_id": "mentor-skud-01",
            "mentor_name": "SkudTurbo",
            "login": "987654",
            "server": "OtherBroker-Demo",
            "event_id": "123456789",
            "position_id": "123456789",
            "event_type": "open",
            "symbol": "EURUSD",
            "side": "buy",
            "volume": 0.1,
        }
        self.assertEqual(bridge.validate_mentor_event(event), event)
        with self.assertRaises(ValueError):
            bridge.validate_mentor_event({**event, "event_type": "delete-all"})

    def test_mentor_event_fans_out_once_to_enrolled_students(self):
        self.assertEqual(self.register_mentor()[0], 200)
        self.assertEqual(self.provision(login="111111", mentor_id="mentor-skud-01")[0], 200)
        self.assertEqual(self.provision(login="222222", mentor_id="mentor-skud-01")[0], 200)
        status, body = self.mentor_event()
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 2)
        duplicate_status, duplicate_body = self.mentor_event()
        self.assertEqual(duplicate_status, 200)
        self.assertTrue(json.loads(duplicate_body)["duplicate"])
        self.assertEqual(self.request("/v1/commands/next?login=111111", token="test-ea-token")[0], 200)
        self.assertEqual(self.request("/v1/commands/next?login=222222", token="test-ea-token")[0], 200)

    def test_mentor_open_event_propagates_sl_tp_to_follower_commands(self):
        self.assertEqual(self.register_mentor()[0], 200)
        self.assertEqual(self.provision(login="111111", mentor_id="mentor-skud-01")[0], 200)
        status, body = self.request("/v1/mentor/events", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
            "event_id": "123456789", "position_id": "123456789",
            "event_type": "open", "symbol": "XAGUSD", "side": "buy", "volume": 0.1,
            "sl_enabled": True, "sl_distance": 0.25,
            "tp_enabled": True, "tp_distance": 0.5,
        })
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)
        command_status, command = self.request("/v1/commands/next?login=111111", token="test-ea-token")
        self.assertEqual(command_status, 200)
        fields = command.decode().split("|")
        self.assertEqual(fields[5], "1")
        self.assertAlmostEqual(float(fields[6]), 0.5)
        self.assertEqual(fields[7], "1")
        self.assertAlmostEqual(float(fields[8]), 0.25)

    def test_mentor_open_event_without_sl_tp_keeps_them_disabled(self):
        self.assertEqual(self.register_mentor()[0], 200)
        self.assertEqual(self.provision(login="111111", mentor_id="mentor-skud-01")[0], 200)
        self.assertEqual(self.mentor_event()[0], 202)
        command_status, command = self.request("/v1/commands/next?login=111111", token="test-ea-token")
        self.assertEqual(command_status, 200)
        fields = command.decode().split("|")
        self.assertEqual(fields[5], "0")
        self.assertEqual(float(fields[6]), 0)
        self.assertEqual(fields[7], "0")
        self.assertEqual(float(fields[8]), 0)

    def test_mentor_event_rejects_enabled_sl_without_distance(self):
        self.assertEqual(self.register_mentor()[0], 200)
        status, body = self.request("/v1/mentor/events", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
            "event_id": "123456789", "position_id": "123456789",
            "event_type": "open", "symbol": "EURUSD", "side": "buy", "volume": 0.1,
            "sl_enabled": True, "sl_distance": 0,
        })
        self.assertEqual(status, 400)
        self.assertIn("sl_distance", json.loads(body)["error"])

    def test_bridge_key_auto_registers_mentor_and_publishes_events(self):
        self.assertEqual(self.provision(login="111111", mentor_id="mentor-skud-01")[0], 200)
        event = {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
            "position_id": "123456789",
            "event_type": "open", "symbol": "EURUSD", "side": "buy", "volume": 0.1,
        }
        status, body = self.request("/v1/mentor/events", "POST", BRIDGE_KEY,
                                    {**event, "event_id": "123456789"})
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)
        later_status, _ = self.request("/v1/mentor/events", "POST", BRIDGE_KEY,
                                       {**event, "event_id": "123456790"})
        self.assertEqual(later_status, 202)

    def test_mentor_event_rejects_unregistered_source_account(self):
        self.register_mentor()
        status, body = self.request("/v1/mentor/events", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "345643", "server": "OtherBroker-Demo",
            "event_id": "123456789", "position_id": "123456789",
            "event_type": "open", "symbol": "EURUSD", "side": "buy", "volume": 0.1,
        })
        self.assertEqual(status, 403)
        self.assertIn("does not match", json.loads(body)["error"])

    def test_student_ea_token_cannot_publish_mentor_event(self):
        self.register_mentor()
        status, _ = self.request("/v1/mentor/events", "POST", "test-ea-token", {
            "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
            "login": "987654", "server": "OtherBroker-Demo",
            "event_id": "123456789", "position_id": "123456789",
            "event_type": "open", "symbol": "EURUSD", "side": "buy", "volume": 0.1,
        })
        self.assertEqual(status, 401)

    def test_mentor_close_targets_only_confirmed_student_ticket(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.mentor_event(event_id="123456789", event_type="open")
        status, command = self.request("/v1/commands/next?login=111111", token="test-ea-token")
        self.assertEqual(status, 200)
        order_id = command.decode().split("|")[0]
        self.assertEqual(self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                      {"status": "placed", "ticket": "778899", "message": "Filled"})[0], 200)
        status, body = self.mentor_event(event_id="123456790", event_type="close")
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)
        close_status, close_command = self.request("/v1/closes/next?login=111111", token="test-ea-token")
        self.assertEqual(close_status, 200)
        self.assertEqual(close_command.decode().split("|")[1:], ["778899", "close"])

    def test_reprovision_updates_credentials_without_duplicate(self):
        self.provision(server="DerivSVG-Server")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            folder_path = db.execute("SELECT folder_path FROM accounts WHERE login='123456'").fetchone()["folder_path"]
        with patch.object(bridge.tm, "stop_account_terminal") as stop_terminal:
            self.provision(server="DerivSVG-Server-03")
        stop_terminal.assert_called_once_with(folder_path)
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        accounts = json.loads(body)["accounts"]
        students = [account for account in accounts if account["role"] == "student"]
        self.assertEqual(len(students), 1)
        self.assertEqual(students[0]["server"], "DerivSVG-Server-03")

    def test_reprovision_keeps_old_credentials_if_terminal_cannot_stop(self):
        self.provision(server="DerivSVG-Server")
        self.set_mentor_ready("123456")
        with patch.object(bridge.tm, "stop_account_terminal", side_effect=RuntimeError("still running")):
            status, body = self.provision(server="DerivSVG-Server-03")
        self.assertEqual(status, 503)
        self.assertIn("still running", json.loads(body)["error"])
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(json.loads(body)["accounts"][0]["server"], "DerivSVG-Server")

    def test_local_order_console_is_served(self):
        status, body = self.request("/client")
        self.assertEqual(status, 200)
        self.assertIn(b"Demo order console", body)

    def test_tp_requires_positive_distance_and_pending_entry(self):
        with self.assertRaises(ValueError):
            bridge.validate_order({"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                                   "entry_price": 1.09, "tp_enabled": True, "tp_distance": 0})
        with self.assertRaises(ValueError):
            bridge.validate_order({"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                                   "entry_price": 0, "tp_enabled": False, "tp_distance": 0})
        with self.assertRaises(ValueError):
            bridge.validate_order({"symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": float("nan"),
                                   "entry_price": 0, "tp_enabled": False, "tp_distance": 0})

    def test_sl_requires_positive_distance_and_valid_flag(self):
        with self.assertRaises(ValueError):
            bridge.validate_order({"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                                   "entry_price": 1.09, "sl_enabled": True, "sl_distance": 0})
        with self.assertRaises(ValueError):
            bridge.validate_order({"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                                   "entry_price": 1.09, "sl_enabled": "yes", "sl_distance": 0.01})
        order = bridge.validate_order({"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                                       "entry_price": 1.09, "sl_enabled": True, "sl_distance": 0.01,
                                       "tp_enabled": True, "tp_distance": 0.02})
        self.assertTrue(order["sl_enabled"])
        self.assertEqual(order["sl_distance"], 0.01)

    def test_command_wire_format_includes_sl_fields(self):
        self.provision()
        token = "test-ea-token"
        self.request("/v1/orders", "POST", BRIDGE_KEY,
                     {"login": "123456", "orders": [
                         {"symbol": "EURUSD", "order_type": "BUY_STOP", "volume": 0.1,
                          "entry_price": 1.09, "tp_enabled": True, "tp_distance": 0.02,
                          "sl_enabled": True, "sl_distance": 0.01}
                     ]},
                     {"Idempotency-Key": "wire-key-1"})
        status, command = self.request("/v1/commands/next?login=123456", token=token)
        self.assertEqual(status, 200)
        fields = command.decode().split("|")
        self.assertEqual(len(fields), 10)
        self.assertEqual(fields[7], "1")
        self.assertAlmostEqual(float(fields[8]), 0.01)
        self.assertEqual(fields[9], "")

    def test_ea_posts_prices_and_client_reads_them_back(self):
        self.provision()
        ticks = [
            {"symbol": "R_10", "bid": 123.45, "ask": 123.46,
             "volume_min": 0.1, "volume_max": 50, "volume_step": 0.1},
            {"symbol": "1HZ100V", "bid": 1420.5, "ask": 1420.51,
             "volume_min": 0.2, "volume_max": 10, "volume_step": 0.2},
        ]
        status, body = self.request("/v1/prices", "POST", "test-ea-token",
                                    {"login": "123456", "ticks": ticks})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["count"], 2)
        status, body = self.request("/v1/prices", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("now", payload)
        self.assertEqual(len(payload["prices"]), 2)
        by_symbol = {price["symbol"]: price for price in payload["prices"]}
        self.assertEqual(by_symbol["R_10"]["bid"], 123.45)
        self.assertEqual(by_symbol["R_10"]["ask"], 123.46)
        self.assertEqual(by_symbol["R_10"]["login"], "123456")
        self.assertEqual(by_symbol["R_10"]["volume_min"], 0.1)
        self.assertEqual(by_symbol["R_10"]["volume_step"], 0.1)
        self.assertGreaterEqual(by_symbol["R_10"]["age_sec"], 0)

    def test_full_mt5_names_with_parentheses_do_not_reject_other_ticks(self):
        self.provision()
        ticks = [
            {"symbol": "Volatility 10 (1s) Index", "bid": 5060.39, "ask": 5060.41,
             "volume_min": 0.1, "volume_max": 50, "volume_step": 0.1},
            {"symbol": "XAUUSD", "bid": 2650.10, "ask": 2650.20,
             "volume_min": 0.01, "volume_max": 100, "volume_step": 0.01},
        ]
        status, body = self.request("/v1/prices", "POST", "test-ea-token",
                                    {"login": "123456", "ticks": ticks})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["count"], 2)
        status, body = self.request("/v1/prices?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertEqual({price["symbol"] for price in json.loads(body)["prices"]},
                         {"Volatility 10 (1s) Index", "XAUUSD"})

    def test_registered_mentor_publishes_prices_with_platform_key(self):
        status, body = self.register_mentor()
        self.assertEqual(status, 200, body)
        self.assertNotIn("mentor_token", json.loads(body))
        status, body = self.request("/v1/prices", "POST", BRIDGE_KEY, {
            "login": "987654",
            "ticks": [{"symbol": "Boom 1000 Index", "bid": 123.4, "ask": 123.5}],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["count"], 1)
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token", {
            "login": "987654",
            "ticks": [{"symbol": "Boom 1000 Index", "bid": 123.5, "ask": 123.6}],
        })[0], 401)
        status, body = self.request("/v1/prices?login=987654", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["prices"][0]["symbol"], "Boom 1000 Index")

    def test_prices_reject_unknown_login_and_bad_symbols(self):
        self.provision()
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "424242", "ticks": [{"symbol": "R_10", "bid": 1, "ask": 2}]})[0], 403)
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "123456", "ticks": [{"symbol": "R_10|x", "bid": 1, "ask": 2}]})[0], 400)
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "123456", "ticks": [{"symbol": "R_10", "bid": "x", "ask": 2}]})[0], 400)
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "123456", "ticks": []})[0], 400)

    def test_prices_require_authentication_on_both_endpoints(self):
        self.provision()
        self.assertEqual(self.request("/v1/prices")[0], 401)
        self.assertEqual(self.request("/v1/prices", "POST", None,
                                      {"login": "123456", "ticks": [{"symbol": "R_10", "bid": 1, "ask": 2}]})[0], 401)

    def test_prices_include_stale_ticks_with_age_sec(self):
        self.provision()
        self.request("/v1/prices", "POST", "test-ea-token",
                     {"login": "123456", "ticks": [{"symbol": "R_10", "bid": 1.1, "ask": 1.2}]})
        with bridge.db_session() as db:
            db.execute("UPDATE prices SET updated_at=? WHERE login='123456'", (bridge.time.time() - 90,))
        status, body = self.request("/v1/prices", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        price = json.loads(body)["prices"][0]
        self.assertGreaterEqual(price["age_sec"], 89)
        self.assertLess(price["age_sec"], 95)

    def test_prices_filter_by_login_and_symbols(self):
        self.provision(login="123456")
        self.provision(login="654321")
        self.request("/v1/prices", "POST", "test-ea-token",
                     {"login": "123456", "ticks": [{"symbol": "R_10", "bid": 1, "ask": 2}]})
        self.request("/v1/prices", "POST", "test-ea-token",
                     {"login": "654321", "ticks": [
                         {"symbol": "R_10", "bid": 3, "ask": 4},
                         {"symbol": "R_25", "bid": 5, "ask": 6},
                     ]})
        status, body = self.request("/v1/prices?login=654321", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        symbols = sorted(price["symbol"] for price in json.loads(body)["prices"])
        self.assertEqual(symbols, ["R_10", "R_25"])
        status, body = self.request("/v1/prices?symbols=R_25", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        prices = json.loads(body)["prices"]
        self.assertEqual(len(prices), 1)
        self.assertEqual(prices[0]["symbol"], "R_25")
        self.assertEqual(prices[0]["login"], "654321")
        self.assertEqual(self.request("/v1/prices?symbols=R_10|bad", token=BRIDGE_KEY)[0], 400)

    def test_prices_default_to_active_accounts_only(self):
        self.provision(login="123456")
        self.provision(login="654321")
        self.request("/v1/accounts/654321/deactivate", "POST", BRIDGE_KEY)
        self.request("/v1/prices", "POST", "test-ea-token",
                     {"login": "654321", "ticks": [{"symbol": "R_10", "bid": 1, "ask": 2}]})
        self.request("/v1/prices", "POST", "test-ea-token",
                     {"login": "123456", "ticks": [{"symbol": "R_10", "bid": 3, "ask": 4}]})
        status, body = self.request("/v1/prices", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        prices = json.loads(body)["prices"]
        self.assertEqual(len(prices), 1)
        self.assertEqual(prices[0]["login"], "123456")

    def test_account_validation(self):
        self.assertEqual(self.request("/v1/accounts", "POST", BRIDGE_KEY,
                                      {"login": "12", "password": "x", "server": "Demo"})[0], 400)
        self.assertEqual(self.request("/v1/accounts", "POST", BRIDGE_KEY,
                                      {"login": "123456", "password": "", "server": "Demo"})[0], 400)
        self.assertEqual(self.request("/v1/accounts", "POST", None,
                                      {"login": "123456", "password": "x", "server": "Demo"})[0], 401)

    def test_accounts_store_and_return_role_and_multiplier(self):
        status, _ = self.provision(role="mentor", volume_multiplier=2.5)
        self.assertEqual(status, 200)
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        account = json.loads(body)["accounts"][0]
        self.assertEqual(account["role"], "mentor")
        self.assertAlmostEqual(account["volume_multiplier"], 2.5)
        self.assertEqual(account["mentor_id"], "")
        # Invalid role and multiplier values are rejected.
        self.assertEqual(self.provision(login="654321", role="admin")[0], 400)
        self.assertEqual(self.provision(login="654321", volume_multiplier=0)[0], 400)
        self.assertEqual(self.provision(login="654321", volume_multiplier=101)[0], 400)
        self.assertEqual(self.provision(login="654321", volume_multiplier="x")[0], 400)
        # Defaults are student / 1.
        self.assertEqual(self.provision(login="654321")[0], 200)
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        accounts = {row["login"]: row for row in json.loads(body)["accounts"]}
        self.assertEqual(accounts["654321"]["role"], "student")
        self.assertAlmostEqual(accounts["654321"]["volume_multiplier"], 1)
        # Re-provisioning without an explicit role keeps the stored role.
        with patch.object(bridge.tm, "stop_account_terminal", lambda folder, timeout_sec=15: None):
            self.assertEqual(self.provision()[0], 200)
        status, body = self.request("/v1/accounts", token=BRIDGE_KEY)
        accounts = {row["login"]: row for row in json.loads(body)["accounts"]}
        self.assertEqual(accounts["123456"]["role"], "mentor")

    def test_mentor_register_with_password_creates_mentor_account(self):
        with patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            status, body = self.request("/v1/mentors", "POST", BRIDGE_KEY, {
                "mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo",
                "login": "987654", "server": "OtherBroker-Demo", "password": "mentor-pass-1",
            })
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["terminal"], "launched")
        ensure.assert_called_once()
        account_arg = ensure.call_args[0][0]
        self.assertEqual(account_arg["role"], "mentor")
        self.assertEqual(account_arg["mentor_meta"],
                         {"mentor_id": "mentor-skud-01", "mentor_name": "SkudTurbo"})
        with bridge.db_session() as db:
            row = db.execute(
                "SELECT mentor_id,role,is_active,folder_path FROM accounts WHERE login='987654'"
            ).fetchone()
        self.assertEqual(row["mentor_id"], "mentor-skud-01")
        self.assertEqual(row["role"], "mentor")
        self.assertTrue(row["is_active"])
        self.assertTrue(row["folder_path"])
        # Registration without a password provisions no terminal.
        with patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure2:
            status, body = self.request("/v1/mentors", "POST", BRIDGE_KEY, {
                "mentor_id": "mentor-two", "mentor_name": "Second",
                "login": "555111", "server": "OtherBroker-Demo",
            })
        self.assertEqual(status, 200)
        ensure2.assert_not_called()
        self.assertNotIn("terminal", json.loads(body))
        # Short passwords are rejected.
        self.assertEqual(self.request("/v1/mentors", "POST", BRIDGE_KEY, {
            "mentor_id": "mentor-three", "mentor_name": "Third",
            "login": "555222", "server": "OtherBroker-Demo", "password": "12345",
        })[0], 400)

    def test_assign_unassign_mentor_endpoint(self):
        self.provision(login="123456")
        self.register_mentor()
        self.assertEqual(self.request("/v1/accounts/999999/mentor", "POST", BRIDGE_KEY,
                                      {"mentor_id": "mentor-skud-01"})[0], 404)
        self.assertEqual(self.request("/v1/accounts/123456/mentor", "POST", BRIDGE_KEY,
                                      {"mentor_id": "no-such-mentor"})[0], 404)
        status, body = self.request("/v1/accounts/123456/mentor", "POST", BRIDGE_KEY,
                                    {"mentor_id": "mentor-skud-01", "volume_multiplier": 2.5})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mentor_id"], "mentor-skud-01")
        with bridge.db_session() as db:
            row = db.execute("SELECT mentor_id,volume_multiplier FROM accounts WHERE login='123456'").fetchone()
        self.assertEqual(row["mentor_id"], "mentor-skud-01")
        self.assertAlmostEqual(row["volume_multiplier"], 2.5)
        # Empty mentor_id unassigns; the multiplier is left alone.
        status, body = self.request("/v1/accounts/123456/mentor", "POST", BRIDGE_KEY, {"mentor_id": ""})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["mentor_id"], "")
        with bridge.db_session() as db:
            row = db.execute("SELECT mentor_id,volume_multiplier FROM accounts WHERE login='123456'").fetchone()
        self.assertEqual(row["mentor_id"], "")
        self.assertAlmostEqual(row["volume_multiplier"], 2.5)
        # Out-of-range multipliers are rejected.
        self.assertEqual(self.request("/v1/accounts/123456/mentor", "POST", BRIDGE_KEY,
                                      {"volume_multiplier": 0.001})[0], 400)
        self.assertEqual(self.request("/v1/accounts/123456/mentor", "POST", BRIDGE_KEY,
                                      {"volume_multiplier": 200})[0], 400)

    def test_launch_endpoint_starts_one_account(self):
        self.provision(login="123456", mentor_id="mentor-skud-01")
        self.set_mentor_ready("123456")
        self.fake_running.add("123456")
        with patch.object(bridge, "LAUNCH_VERIFY_DELAY_SEC", 0), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")), \
             patch.object(bridge.tm, "running_logins", return_value={"123456", "987654"}):
            status, _ = self.request("/v1/accounts/123456/launch", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200)
        with bridge.db_session() as db:
            row = db.execute("SELECT is_active FROM accounts WHERE login='123456'").fetchone()
        self.assertEqual(row["is_active"], 1)

    def test_launch_endpoint_rejects_unknown_or_inactive(self):
        self.assertEqual(self.request("/v1/accounts/999999/launch", "POST", BRIDGE_KEY)[0], 404)
        self.provision(login="123456", mentor_id="mentor-skud-01")
        self.set_mentor_ready("123456")
        with patch.object(bridge.tm, "stop_account_terminal"):
            self.assertEqual(self.request("/v1/accounts/123456/deactivate", "POST", BRIDGE_KEY)[0], 200)
        self.assertEqual(self.request("/v1/accounts/123456/launch", "POST", BRIDGE_KEY)[0], 409)

    def test_launch_missing_batch_respects_limit(self):
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self.provision(login="333333", mentor_id="mentor-skud-01")
        self.set_mentor_ready("111111", "222222", "333333")

        def fake_ensure(account):
            type(self).fake_running.add(str(account["login"]))
            return True, "launched"

        with patch.object(bridge.tm, "ensure_terminal", side_effect=fake_ensure):
            first = bridge.launch_missing_batch(2)
            self.assertEqual(first["launch_requested"], 2)
            self.assertEqual(first["remaining"], 1)

            second = bridge.launch_missing_batch(2)
            self.assertEqual(second["launch_requested"], 1)
            self.assertEqual(second["remaining"], 0)

            third = bridge.launch_missing_batch(2)
            self.assertEqual(third["launch_requested"], 0)
            self.assertEqual(third["already_running"], 4)

    def test_single_launch_prompt_launches_only_that_account(self):
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self.set_mentor_ready("111111", "222222")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='222222'")
        with patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            bridge._launch_single_login("222222")
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0]["login"], "222222")
        # An explicit operator launch wakes a sleeping account.
        self.assertEqual(self._asleep_flag("222222"), 0)

    def test_single_launch_prompt_rejects_unknown_or_inactive(self):
        self.provision(login="111111", mentor_id="mentor-skud-01")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET is_active=0 WHERE login='111111'")
        with patch.object(bridge.tm, "ensure_terminal") as ensure:
            bridge._launch_single_login("111111")
            bridge._launch_single_login("999999")
        ensure.assert_not_called()

    def test_mentor_open_event_scales_follower_volumes(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01", volume_multiplier=2)
        self.provision(login="222222", mentor_id="mentor-skud-01", volume_multiplier=0.35)
        self.provision(login="333333", mentor_id="mentor-skud-01", volume_multiplier=100)
        limits = {
            "111111": {"volume_min": 0.01, "volume_max": 50, "volume_step": 0.01},
            "222222": {"volume_min": 0.01, "volume_max": 50, "volume_step": 0.02},
            "333333": {"volume_min": 0.01, "volume_max": 5, "volume_step": 0.01},
        }
        for login, limit in limits.items():
            status, _ = self.request("/v1/prices", "POST", "test-ea-token",
                                     {"login": login, "ticks": [{"symbol": "EURUSD", "bid": 1.1, "ask": 1.2,
                                                                 **limit}]})
            self.assertEqual(status, 200)
        status, body = self.mentor_event()
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 3)
        with bridge.db_session() as db:
            rows = db.execute("SELECT login,volume FROM orders WHERE status='queued'").fetchall()
        volumes = {row["login"]: row["volume"] for row in rows}
        self.assertEqual(len(volumes), 3)
        # 0.1 * 2 within reported limits.
        self.assertAlmostEqual(volumes["111111"], 0.2)
        # 0.1 * 0.35 = 0.035, floored to the 0.02 step grid: 0.03 is not a
        # multiple of 0.02 and would be rejected as an invalid volume.
        self.assertAlmostEqual(volumes["222222"], 0.02)
        # 0.1 * 100 = 10 clamped to the reported volume_max of 5.
        self.assertAlmostEqual(volumes["333333"], 5.0)

    def test_mentor_open_event_scales_without_price_limits(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01", volume_multiplier=0.5)
        status, body = self.mentor_event()
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)
        with bridge.db_session() as db:
            row = db.execute("SELECT volume FROM orders WHERE status='queued'").fetchone()
        # No verified limits: the mentor's volume passes through unchanged so
        # the order can never be rejected as an invalid lot size.
        self.assertAlmostEqual(row["volume"], 0.1)

    def test_mentor_open_event_ignores_unverified_price_limits(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01", volume_multiplier=0.25)
        # A tick without volume limits leaves the price row flagged unverified.
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "111111", "ticks": [{"symbol": "EURUSD", "bid": 1.1, "ask": 1.2}]})[0],
                         200)
        self.assertEqual(self.mentor_event()[0], 202)
        with bridge.db_session() as db:
            row = db.execute("SELECT volume FROM orders WHERE status='queued'").fetchone()
        self.assertAlmostEqual(row["volume"], 0.1)

    def _report_balance(self, login, balance, margin_mode="hedging"):
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token",
                                 {"login": login, "connected": True, "message": "ok",
                                  "server": "DerivSVG-Server-02", "balance": balance,
                                  "currency": "USD", "margin_mode": margin_mode})
        self.assertEqual(status, 200)

    def _asleep_flag(self, login):
        with bridge.db_session() as db:
            return db.execute("SELECT asleep FROM accounts WHERE login=?", (login,)).fetchone()["asleep"]

    def test_zero_balance_terminal_is_paused_after_sustained_zero(self):
        self.provision(login="123456")
        self._report_balance("123456", 0)
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.patrol_zero_balances(now=time.time())
            stop.assert_not_called()
            # Simulate the zero balance having persisted past the sleep threshold.
            bridge._zero_since["123456"] = time.time() - bridge.ZERO_BALANCE_SLEEP_AFTER - 5
            bridge.patrol_zero_balances(now=time.time())
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_funded_account_is_never_paused(self):
        self.provision(login="123456")
        self._report_balance("123456", 250.0)
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop:
            bridge.patrol_zero_balances(now=time.time())
            bridge.patrol_zero_balances(now=time.time() + bridge.ZERO_BALANCE_SLEEP_AFTER + 5)
            stop.assert_not_called()
        self.assertEqual(self._asleep_flag("123456"), 0)

    def test_woken_sleeper_with_funds_resumes_copying(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            bridge.funds_check_pass(now=time.time())
            ensure.assert_called_once()
            self.assertEqual(bridge._last_woken_login, "123456")
            self._report_balance("123456", 250.0)
            bridge.funds_check_pass(now=time.time() + 60)
            stop.assert_not_called()
        self.assertEqual(self._asleep_flag("123456"), 0)

    def test_woken_sleeper_without_funds_is_paused_again(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.funds_check_pass(now=time.time())
            self._report_balance("123456", 0)
            bridge.funds_check_pass(now=time.time() + 60)
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_boot_classification_pauses_last_known_zero_accounts(self):
        self.provision(login="111111")
        self.provision(login="222222")
        self.provision(login="333333")
        self.provision(login="444444")
        self._report_balance("111111", 0)
        self._report_balance("222222", 300.0)
        self._report_balance("444444", 500.0, margin_mode="netting")
        # 333333 never reported: benefit of the doubt, it launches normally.
        with patch.object(bridge.tm, "running_logins", return_value=set()):
            bridge.classify_zero_balance_sleepers()
        self.assertEqual(self._asleep_flag("111111"), 1)
        self.assertEqual(self._asleep_flag("222222"), 0)
        self.assertEqual(self._asleep_flag("333333"), 0)
        self.assertEqual(self._asleep_flag("444444"), 1)

    def test_netting_account_is_paused_on_first_report(self):
        self.provision(login="123456")
        self._report_balance("123456", 500.0, margin_mode="netting")
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.patrol_zero_balances(now=time.time())
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_netting_sleeper_resumes_after_switching_to_hedging(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.funds_check_pass(now=time.time())
            self._report_balance("123456", 250.0, margin_mode="hedging")
            bridge.funds_check_pass(now=time.time() + 60)
            stop.assert_not_called()
        self.assertEqual(self._asleep_flag("123456"), 0)

    def test_netting_sleeper_still_netting_is_paused_again(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.funds_check_pass(now=time.time())
            self._report_balance("123456", 250.0, margin_mode="netting")
            bridge.funds_check_pass(now=time.time() + 60)
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_sleeping_accounts_receive_no_copies(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='222222'")
        status, body = self.mentor_event()
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["queued"], 1)

    def test_reconnecting_wakes_a_sleeping_account(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='123456'")
        with patch.object(bridge.tm, "stop_account_terminal", lambda folder, timeout_sec=15: None):
            self.provision(login="123456")
        self.assertEqual(self._asleep_flag("123456"), 0)

    def test_reconnect_restarts_terminal_even_with_same_credentials(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "message": "MT5 login successful", "server": "DerivSVG-Server-02",
            "balance": 500, "currency": "USD", "margin_mode": "hedging",
        })
        with bridge.db_session() as db:
            previous = db.execute(
                "SELECT last_seen FROM terminal_status WHERE login='123456'"
            ).fetchone()["last_seen"]
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            self.provision(login="123456")
        stop.assert_called_once()
        ensure.assert_called_once()
        with bridge.db_session() as db:
            row = db.execute(
                "SELECT connected,last_seen,message FROM terminal_status WHERE login='123456'"
            ).fetchone()
        self.assertFalse(row["connected"])
        self.assertEqual(row["last_seen"], previous)
        self.assertIn("waiting for a fresh EA heartbeat", row["message"])

    def test_reconcile_leaves_sleeping_accounts_paused(self):
        self.provision(login="111111")
        self.provision(login="222222")
        self.set_mentor_ready("111111", "222222")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='222222'")
        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            result = bridge.reconcile_missing_terminals()
        launched = [item["login"] for item in result["results"]]
        self.assertEqual(launched, ["987654", "111111"])
        ensure.assert_called_once()

    def test_reconcile_backs_off_terminal_that_dies_after_launch(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            first = bridge.reconcile_missing_terminals()
            self.assertEqual(first["launch_requested"], 1)
            # Process died before it was ever seen running: do not relaunch.
            ensure.reset_mock()
            second = bridge.reconcile_missing_terminals()
            self.assertEqual(second["launch_requested"], 0)
            self.assertEqual([r["status"] for r in second["results"] if r["login"] == "123456"], ["backoff"])
            ensure.assert_not_called()

        # Once the backoff window passes, recovery tries again.
        bridge._recent_auto_launches["123456"] = time.time() - bridge.LAUNCH_BACKOFF_SEC - 1
        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            third = bridge.reconcile_missing_terminals()
        self.assertEqual(third["launch_requested"], 1)
        ensure.assert_called_once()
        self.assertEqual(bridge._auto_launch_failures["123456"], 1)

        # Seeing a process without a fresh heartbeat does not clear its retry history.
        with patch.object(bridge.tm, "running_logins", return_value={"987654", "123456"}):
            bridge.reconcile_missing_terminals()
        self.assertIn("123456", bridge._recent_auto_launches)
        self.assertEqual(bridge._auto_launch_failures["123456"], 1)

        with patch.object(bridge.tm, "running_logins", return_value={"987654"}), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            still_backing_off = bridge.reconcile_missing_terminals()
        self.assertEqual(
            [r["status"] for r in still_backing_off["results"] if r["login"] == "123456"],
            ["backoff"],
        )
        ensure.assert_not_called()

        # Only a fresh EA heartbeat resets the accumulated failures.
        self._report_balance("123456", 100)
        with patch.object(bridge.tm, "running_logins", return_value={"987654", "123456"}):
            bridge.reconcile_missing_terminals()
        self.assertNotIn("123456", bridge._recent_auto_launches)
        self.assertNotIn("123456", bridge._auto_launch_failures)

    def test_launch_endpoint_wakes_a_sleeping_account(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        self.fake_running.add("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='123456'")
        with patch.object(bridge, "LAUNCH_VERIFY_DELAY_SEC", 0), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")), \
             patch.object(bridge.tm, "running_logins", return_value={"123456", "987654"}):
            status, body = self.request("/v1/accounts/123456/launch", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["launched"])
        self.assertEqual(self._asleep_flag("123456"), 0)

    def test_launch_reports_when_terminal_exits_immediately(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with patch.object(bridge, "LAUNCH_VERIFY_DELAY_SEC", 0), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")), \
             patch.object(bridge.tm, "running_logins", return_value={"987654"}):
            status, body = self.request("/v1/accounts/123456/launch", "POST", BRIDGE_KEY)
        self.assertEqual(status, 503)
        self.assertIn("exited immediately", json.loads(body)["message"])

    def test_restart_endpoint_stops_then_launches(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        self.request("/v1/terminal/status", "POST", "test-ea-token", {
            "login": "123456", "connected": True, "trading_allowed": True,
            "message": "MT5 login successful", "server": "DerivSVG-Server-02",
            "balance": 500, "currency": "USD", "margin_mode": "hedging",
        })
        with bridge.db_session() as db:
            previous = db.execute(
                "SELECT last_seen FROM terminal_status WHERE login='123456'"
            ).fetchone()["last_seen"]
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1 WHERE login='123456'")
        with patch.object(bridge, "LAUNCH_VERIFY_DELAY_SEC", 0), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure, \
             patch.object(bridge.tm, "running_logins", return_value={"123456", "987654"}):
            status, body = self.request("/v1/accounts/123456/restart", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        stop.assert_called_once()
        ensure.assert_called_once()
        # An operator restart also wakes a paused account.
        self.assertEqual(self._asleep_flag("123456"), 0)
        with bridge.db_session() as db:
            heartbeat = db.execute(
                "SELECT connected,last_seen,message FROM terminal_status WHERE login='123456'"
            ).fetchone()
        self.assertFalse(heartbeat["connected"])
        self.assertEqual(heartbeat["last_seen"], previous)
        self.assertIn("waiting for a fresh EA heartbeat", heartbeat["message"])
        self.assertEqual(self.request("/v1/accounts/999999/restart", "POST", BRIDGE_KEY)[0], 404)

    def test_pause_endpoint_stops_and_skips_future_bringups(self):
        self.provision(login="123456")
        self.assertEqual(self.request("/v1/accounts/123456/pause", "POST")[0], 401)
        self.assertEqual(self.request("/v1/accounts/999999/pause", "POST", BRIDGE_KEY)[0], 404)
        with patch.object(bridge.tm, "stop_account_terminal") as stop:
            status, body = self.request("/v1/accounts/123456/pause", "POST", BRIDGE_KEY)
        self.assertEqual(status, 200, body)
        stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)
        # A paused account is skipped by the next bring-up entirely.
        with patch.object(bridge.tm, "running_logins", return_value=set()), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            result = bridge.reconcile_missing_terminals()
        self.assertEqual([item["login"] for item in result["results"]], [])
        ensure.assert_not_called()

    def test_funds_check_backs_off_accounts_that_never_report(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal", lambda folder, timeout_sec=15: None), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            # Wake it; it never heartbeats, so the check fails and backs off.
            bridge.funds_check_pass(now=time.time())
            ensure.assert_called_once()
            bridge.funds_check_pass(now=time.time() + bridge.ZERO_BALANCE_CHECK_INTERVAL + 5)
            self.assertEqual(bridge._check_failures.get("123456"), 1)
            self.assertGreater(bridge._next_check_at["123456"], time.time())
            # Next pass: the same account is still backing off, so nothing launches.
            bridge.funds_check_pass(now=time.time() + bridge.ZERO_BALANCE_CHECK_INTERVAL * 2 + 10)
            ensure.assert_called_once()

    def test_expire_stale_orders_globally_for_silent_logins(self):
        self.provision(login="123456")
        _, created_body = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                       {"login": "123456", "orders": [{
                                           "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                                       }]},
                                       {"Idempotency-Key": "global-expire-01"})
        order_id = json.loads(created_body)["orders"][0]["id"]
        # The terminal never polls; age the order past the TTL and sweep globally.
        with bridge.db_session() as db:
            db.execute("UPDATE orders SET created_at=? WHERE id=?",
                       (time.time() - bridge.ORDER_TTL_SECONDS - 5, order_id))
        bridge.expire_stale_orders()
        status, body = self.request(f"/v1/orders/{order_id}", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["status"], "failed")
        self.assertIn("expired", result["result_message"].lower())

    def test_mentor_event_fails_fast_for_symbol_unavailable_accounts(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        # 111111 is live and reports prices, but not for EURUSD.
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "111111", "ticks": [{"symbol": "Boom 1000 Index",
                                                                     "bid": 100.0, "ask": 100.5}]})[0], 200)
        # 222222 has never reported prices: benefit of the doubt, order queued.
        status, body = self.mentor_event(event_id="8800000001", position_id="8800000001")
        self.assertEqual(status, 202, body)
        result = json.loads(body)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped_unavailable_symbol"], 1)
        with bridge.db_session() as db:
            rows = {row["login"]: dict(row) for row in db.execute(
                "SELECT login,status,result_message FROM orders WHERE source_event_id='8800000001'"
            ).fetchall()}
        self.assertEqual(rows["111111"]["status"], "failed")
        self.assertIn("not available", rows["111111"]["result_message"])
        self.assertEqual(rows["222222"]["status"], "queued")

    def test_trade_log_returns_trades_and_per_account_history(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self.assertEqual(self.mentor_event()[0], 202)
        # 111111 takes the trade; 222222 is rejected by its EA.
        for login, result in (("111111", "placed"), ("222222", "rejected")):
            status, command = self.request(f"/v1/commands/next?login={login}", token="test-ea-token")
            self.assertEqual(status, 200)
            order_id = command.decode().split("|")[0]
            self.assertEqual(self.request(
                f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                {"status": result,
                 "ticket": "555" if result == "placed" else "",
                 "message": "" if result == "placed" else "OrderSend failed, error 4756, retcode 10013"},
            )[0], 200)
        # Fleet view: one trade with a per-account breakdown.
        status, body = self.request("/v1/trade-log", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        trades = json.loads(body)["trades"]
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["counts"].get("placed"), 1)
        self.assertEqual(trades[0]["counts"].get("rejected"), 1)
        self.assertEqual(len(trades[0]["accounts"]), 2)
        # Account view: did this login take the trade?
        status, body = self.request("/v1/trade-log?login=111111", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        view = json.loads(body)
        self.assertEqual(len(view["orders"]), 1)
        self.assertEqual(view["orders"][0]["status"], "placed")
        self.assertEqual(view["orders"][0]["ticket"], "555")
        status, body = self.request("/v1/trade-log?login=222222", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        self.assertIn("retcode 10013", json.loads(body)["orders"][0]["result_message"])
        # Auth and validation.
        self.assertEqual(self.request("/v1/trade-log")[0], 401)
        self.assertEqual(self.request("/v1/trade-log?login=abc", token=BRIDGE_KEY)[0], 400)

    def test_restart_dark_restarts_only_stale_accounts(self):
        self.provision(login="111111")
        self.provision(login="222222")
        self.set_mentor_ready("111111", "222222")
        self._report_balance("111111", 100.0)
        self._report_balance("222222", 100.0)
        with bridge.db_session() as db:
            db.execute(
                "UPDATE terminal_status SET last_seen=? WHERE login='222222'",
                (time.time() - bridge.HEARTBEAT_STALE_SEC * 4 - 1,),
            )
            previous = db.execute(
                "SELECT last_seen FROM terminal_status WHERE login='222222'"
            ).fetchone()["last_seen"]
        with patch.object(bridge.tm, "running_logins", return_value={"111111", "987654"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")) as ensure:
            result = bridge.restart_dark_terminals()
        self.assertEqual(result["dark"], 1)
        self.assertEqual(result["restarted"], 1)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[0]["login"], "222222")
        stop.assert_not_called()
        with bridge.db_session() as db:
            heartbeat = db.execute(
                "SELECT connected,last_seen,message FROM terminal_status WHERE login='222222'"
            ).fetchone()
        self.assertFalse(heartbeat["connected"])
        self.assertEqual(heartbeat["last_seen"], previous)
        self.assertIn("waiting for a fresh EA heartbeat", heartbeat["message"])

    def test_restart_dark_endpoint_requires_auth_and_starts(self):
        self.assertEqual(self.request("/v1/terminals/restart-dark", "POST")[0], 401)
        with patch.object(bridge, "restart_dark_terminals",
                          return_value={"dark": 0, "restarted": [], "failed": []}):
            status, body = self.request("/v1/terminals/restart-dark", "POST", BRIDGE_KEY)
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["status"], "started")

    def test_logs_endpoint_tails_and_filters(self):
        with tempfile.TemporaryDirectory() as log_dir:
            log_path = Path(log_dir) / "bridge.log"
            log_path.write_text(
                "line one alpha\nline two bravo\nline three alpha\n", encoding="utf-8",
            )
            with patch.dict(os.environ, {"SKUD_LOG_DIR": log_dir}):
                self.assertEqual(self.request("/v1/logs")[0], 401)
                status, body = self.request("/v1/logs?contains=alpha", token=BRIDGE_KEY)
                self.assertEqual(status, 200)
                result = json.loads(body)
                self.assertEqual(result["lines"], ["line one alpha", "line three alpha"])
                self.assertEqual(result["files"], ["current"])
                self.assertFalse(result["truncated"])
                status, body = self.request("/v1/logs", token=BRIDGE_KEY)
                self.assertEqual(len(json.loads(body)["lines"]), 3)
                self.assertEqual(self.request("/v1/logs?file=2020-01-01", token=BRIDGE_KEY)[0], 404)
                self.assertEqual(self.request("/v1/logs?file=..%2Fsecret", token=BRIDGE_KEY)[0], 400)

    def test_mentor_event_skips_accounts_dark_beyond_the_ttl(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self._report_balance("111111", 100.0)
        # 222222 never reported and has been idle far beyond the dark-skip threshold.
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET updated_at=? WHERE login='222222'",
                       (time.time() - bridge.FANOUT_DARK_SKIP_SECONDS - 60,))
        status, body = self.mentor_event(event_id="8800000002", position_id="8800000002")
        self.assertEqual(status, 202, body)
        result = json.loads(body)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped_dark"], 1)
        with bridge.db_session() as db:
            rows = {row["login"] for row in db.execute(
                "SELECT login FROM orders WHERE source_event_id='8800000002'"
            ).fetchall()}
        self.assertEqual(rows, {"111111"})

    def test_mentor_event_skips_accounts_never_authorized_by_the_broker(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self._report_balance("111111", 100.0)
        # 222222's EA checks in, but the broker has never authorized the login.
        status, _ = self.request("/v1/terminal/status", "POST", "test-ea-token",
                                 {"login": "222222", "connected": False,
                                  "message": "authorization failed",
                                  "server": "DerivSVG-Server-02"})
        self.assertEqual(status, 200)
        status, body = self.mentor_event(event_id="8800000004", position_id="8800000004")
        self.assertEqual(status, 202, body)
        result = json.loads(body)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped_unauthorized"], 1)
        with bridge.db_session() as db:
            rows = {row["login"] for row in db.execute(
                "SELECT login FROM orders WHERE source_event_id='8800000004'"
            ).fetchall()}
        self.assertEqual(rows, {"111111"})

    def _log_records(self, level):
        records = []
        handler = logging.Handler()
        handler.setLevel(level)
        handler.emit = records.append
        bridge.LOG.addHandler(handler)
        self.addCleanup(bridge.LOG.removeHandler, handler)
        return records

    def test_status_transitions_log_once_and_reserve_warning_for_never_connected(self):
        with self.assertLogs(bridge.LOG, level="INFO") as captured:
            bridge._log_status_transition("123456", None, False, True,
                                          "DerivSVG-Server-02", 100.0, "USD", "hedging")
        self.assertTrue(any("is now connected" in line for line in captured.output))
        with self.assertLogs(bridge.LOG, level="WARNING") as captured:
            bridge._log_status_transition("123456", None, False, False,
                                          "DerivSVG-Server-02", 0.0, "", "")
        self.assertTrue(any("broker login failed" in line for line in captured.output))
        warnings = self._log_records(logging.WARNING)
        # Within the cooldown a repeat failure stays silent, even after a flap.
        bridge._log_status_transition("123456", True, False, False,
                                      "DerivSVG-Server-02", 0.0, "", "")
        # A previously-connected account dropping is info, not a credentials warning.
        bridge._log_status_transition("654321", True, True, False,
                                      "DerivSVG-Server-02", 0.0, "", "")
        self.assertEqual([r for r in warnings if r.levelno >= logging.WARNING], [])
        infos = self._log_records(logging.INFO)
        # No transition, no log.
        bridge._log_status_transition("654321", True, True, True,
                                      "DerivSVG-Server-02", 100.0, "USD", "hedging")
        self.assertEqual(infos, [])

    def test_mentor_event_queues_accounts_dark_less_than_the_skip_threshold(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self._report_balance("111111", 100.0)
        # Heartbeat older than the order TTL but inside the dark-skip window:
        # the account may still revive and fill, so the order is queued.
        with bridge.db_session() as db:
            db.execute("UPDATE terminal_status SET last_seen=? WHERE login='111111'",
                       (time.time() - bridge.ORDER_TTL_SECONDS - 60,))
        status, body = self.mentor_event(event_id="8800000003", position_id="8800000003")
        self.assertEqual(status, 202, body)
        result = json.loads(body)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["skipped_dark"], 0)

    def test_funds_check_ignores_heartbeat_from_before_the_wake(self):
        self.provision(login="123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal", lambda folder, timeout_sec=15: None), \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.funds_check_pass(now=time.time())
            # A stale pre-wake heartbeat with funds must NOT pass the check.
            self._report_balance("123456", 500.0)
            with bridge.db_session() as db:
                db.execute("UPDATE terminal_status SET last_seen=? WHERE login='123456'",
                           (time.time() - 3600,))
            bridge.funds_check_pass(now=time.time() + 60)
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_active_accounts_cannot_share_a_terminal_folder(self):
        self.provision(login="111111")
        self.provision(login="222222")
        with bridge.db_session() as db:
            folder = db.execute(
                "SELECT folder_path FROM accounts WHERE login='111111'"
            ).fetchone()["folder_path"]
        with self.assertRaises(sqlite3.IntegrityError):
            with bridge.db_session() as db:
                db.execute("UPDATE accounts SET folder_path=? WHERE login='222222'", (folder,))

    def test_dust_balance_account_is_paused(self):
        self.provision(login="123456")
        self._report_balance("123456", 0.03)
        with patch.object(bridge.tm, "running_logins", return_value={"123456"}), \
             patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.patrol_zero_balances(now=time.time())
            bridge._zero_since["123456"] = time.time() - bridge.ZERO_BALANCE_SLEEP_AFTER - 5
            bridge.patrol_zero_balances(now=time.time())
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_woken_sleeper_with_dust_balance_is_paused_again(self):
        self.provision(login="123456")
        self.set_mentor_ready("123456")
        with bridge.db_session() as db:
            db.execute("UPDATE accounts SET asleep=1,updated_at=? WHERE login='123456'",
                       (time.time() - 10_000,))
        with patch.object(bridge.tm, "stop_account_terminal") as stop, \
             patch.object(bridge.tm, "ensure_terminal", return_value=(True, "launched")):
            bridge.funds_check_pass(now=time.time())
            self._report_balance("123456", 0.50)
            bridge.funds_check_pass(now=time.time() + 60)
            stop.assert_called_once()
        self.assertEqual(self._asleep_flag("123456"), 1)

    def test_status_reports_last_trade_issue(self):
        self.provision(login="123456")
        _, created = self.request("/v1/orders", "POST", BRIDGE_KEY,
                                  {"login": "123456", "orders": [{
                                      "symbol": "EURUSD", "order_type": "MARKET_BUY", "volume": 0.1,
                                  }]},
                                  {"Idempotency-Key": "issue-01"})
        order_id = json.loads(created)["orders"][0]["id"]
        self.assertEqual(self.request("/v1/commands/next?login=123456", token="test-ea-token")[0], 200)
        self.assertEqual(self.request(
            f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
            {"status": "rejected", "ticket": "",
             "message": "Insufficient margin: need 100.00 USD, free 5.00"},
        )[0], 200)
        status, body = self.request("/v1/status?login=123456", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        issue = json.loads(body)["last_trade_issue"]
        self.assertIn("Insufficient margin", issue["result_message"])
        self.assertEqual(issue["status"], "rejected")

    def test_delivery_summary_logged_once_all_copies_final(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.provision(login="222222", mentor_id="mentor-skud-01")
        self.assertEqual(self.mentor_event()[0], 202)
        # Copies still queued: no receipt yet.
        bridge.summarize_deliveries()
        with bridge.db_session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM delivery_logs").fetchone()["c"], 0)
        # One client takes the trade, the other is rejected by the broker.
        for login, result in (("111111", "placed"), ("222222", "rejected")):
            status, command = self.request(f"/v1/commands/next?login={login}", token="test-ea-token")
            self.assertEqual(status, 200)
            order_id = command.decode().split("|")[0]
            self.assertEqual(self.request(f"/v1/commands/{order_id}/result", "POST", "test-ea-token",
                                          {"status": result,
                                           "ticket": "777" if result == "placed" else "",
                                           "message": ""})[0], 200)
        with self.assertLogs("skud.bridge", level="INFO") as captured:
            bridge.summarize_deliveries()
        receipts = [line for line in captured.output if "Delivery" in line]
        self.assertEqual(len(receipts), 1)
        self.assertIn("1/2 placed", receipts[0])
        self.assertIn("1 rejected by broker", receipts[0])
        # The receipt is logged once only.
        bridge.summarize_deliveries()
        with bridge.db_session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) AS c FROM delivery_logs").fetchone()["c"], 1)

    def test_scaled_volume_snaps_up_to_coarse_symbol_minimum(self):
        self.register_mentor()
        self.provision(login="111111", mentor_id="mentor-skud-01", volume_multiplier=0.25)
        self.assertEqual(self.request("/v1/prices", "POST", "test-ea-token",
                                      {"login": "111111", "ticks": [{"symbol": "EURUSD", "bid": 1.1, "ask": 1.2,
                                                                     "volume_min": 0.2, "volume_max": 50,
                                                                     "volume_step": 0.2}]})[0],
                         200)
        self.assertEqual(self.mentor_event()[0], 202)
        with bridge.db_session() as db:
            row = db.execute("SELECT volume FROM orders WHERE status='queued'").fetchone()
        # 0.1 * 0.25 = 0.025 is below the 0.2 minimum; the smallest valid
        # volume is used instead of an invalid one.
        self.assertAlmostEqual(row["volume"], 0.2)

    def test_mentors_list_and_detail_shapes(self):
        self.assertEqual(self.register_mentor()[0], 200)
        self.provision(login="111111", mentor_id="mentor-skud-01")
        self.request("/v1/terminal/status", "POST", "test-ea-token",
                     {"login": "111111", "connected": True, "message": "MT5 login successful",
                      "server": "DerivSVG-Server-02", "balance": 1000.5, "currency": "USD"})
        self.assertEqual(self.mentor_event()[0], 202)
        self.assertEqual(self.request("/v1/mentors")[0], 401)
        status, body = self.request("/v1/mentors", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        mentors = json.loads(body)["mentors"]
        self.assertEqual(len(mentors), 1)
        self.assertEqual(mentors[0]["mentor_id"], "mentor-skud-01")
        self.assertEqual(mentors[0]["active_followers"], 1)
        self.assertNotIn("token_hash", mentors[0])
        status, body = self.request("/v1/mentors/mentor-skud-01", token=BRIDGE_KEY)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertNotIn("token_hash", payload["mentor"])
        self.assertEqual(payload["mentor"]["login"], "987654")
        self.assertEqual(len(payload["followers"]), 1)
        follower = payload["followers"][0]
        self.assertEqual(follower["login"], "111111")
        self.assertEqual(follower["role"], "student")
        self.assertAlmostEqual(follower["volume_multiplier"], 1)
        self.assertTrue(follower["connected"])
        self.assertEqual(follower["balance"], 1000.5)
        self.assertEqual(follower["currency"], "USD")
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(payload["events"][0]["event_id"], "123456789")
        self.assertEqual(payload["events"][0]["symbol"], "EURUSD")
        self.assertEqual(self.request("/v1/mentors/no-such-mentor", token=BRIDGE_KEY)[0], 404)

    def test_sync_chart_inputs_rewrites_mentor_chart_keys(self):
        chart = Path(self.temp_dir.name) / "mentor-profile.chr"
        chart.write_text(
            "[Experts]\r\nMentorToken=old\r\nMentorId=old-id\r\nMentorName=old-name\r\nEaToken=keep\r\n",
            encoding="utf-16",
        )
        with patch.object(bridge.tm, "MENTOR_BRIDGE_KEY", "platform-bridge-key-1"):
            bridge.tm.sync_chart_inputs(chart, {
                "BridgeKey": bridge.tm.MENTOR_BRIDGE_KEY,
                "MentorId": "mentor-skud-01",
                "MentorName": "SkudTurbo",
            })
        text = chart.read_text(encoding="utf-16")
        self.assertIn("BridgeKey=platform-bridge-key-1", text)
        self.assertNotIn("MentorToken=", text)
        self.assertIn("MentorId=mentor-skud-01", text)
        self.assertIn("MentorName=SkudTurbo", text)
        self.assertIn("EaToken=keep", text)

    def test_master_webrequest_settings_are_synced_to_managed_terminal(self):
        master = Path(self.temp_dir.name) / "master"
        terminal = Path(self.temp_dir.name) / "slot"
        master_config = master / "Config" / "common.ini"
        terminal_config = terminal / "Config" / "common.ini"
        master_config.parent.mkdir(parents=True)
        terminal_config.parent.mkdir(parents=True)
        master_config.write_text(
            "[Experts]\r\nAllowLiveTrading=1\r\nWebRequest=1\r\n"
            "WebRequestUrl=https://skud.toporapula.dev\r\n"
            "WebRequestUrl=http://127.0.0.1:8765\r\n[Objects]\r\nKeep=master\r\n",
            encoding="utf-16",
        )
        terminal_config.write_text(
            "[Experts]\r\nAllowLiveTrading=0\r\nWebRequest=0\r\n"
            "WebRequestUrl=https://old.example\r\nCustom=keep\r\n[Objects]\r\nKeep=slot\r\n",
            encoding="utf-16",
        )

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)):
            bridge.tm.sync_master_webrequest_settings(terminal)

        text = terminal_config.read_text(encoding="utf-16")
        self.assertIn("AllowLiveTrading=0", text)
        self.assertIn("WebRequest=1", text)
        self.assertIn("WebRequestUrl=https://skud.toporapula.dev", text)
        self.assertIn("WebRequestUrl=http://127.0.0.1:8765", text)
        self.assertNotIn("old.example", text)
        self.assertIn("Custom=keep", text)
        self.assertIn("Keep=slot", text)

    def test_master_webrequest_settings_require_enabled_url_allowlist(self):
        master = Path(self.temp_dir.name) / "master-missing-webrequest"
        terminal = Path(self.temp_dir.name) / "slot-missing-webrequest"
        config = master / "Config" / "common.ini"
        config.parent.mkdir(parents=True)
        config.write_text("[Experts]\r\nWebRequest=0\r\nWebRequestUrl=\r\n", encoding="utf-8")

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)):
            with self.assertRaisesRegex(RuntimeError, "are incomplete"):
                bridge.tm.sync_master_webrequest_settings(terminal)

    def test_managed_terminal_launch_syncs_master_webrequest_settings(self):
        master = Path(self.temp_dir.name) / "launch-master"
        terminal = Path(self.temp_dir.name) / "launch-slot"
        config = master / "Config" / "common.ini"
        config.parent.mkdir(parents=True)
        config.write_text(
            "[Experts]\r\nWebRequest=1\r\nWebRequestUrl=https://skud.toporapula.dev\r\n",
            encoding="utf-8",
        )
        terminal.mkdir(parents=True)
        (terminal / "terminal64.exe").write_text("fake", encoding="utf-8")

        with (
            patch.object(bridge.tm, "TERMINAL_MASTER", str(master)),
            patch.object(bridge.tm, "running_logins", return_value=set()),
            patch.object(bridge.tm, "LAUNCH_STAGGER_SEC", 0),
            patch.object(bridge.tm, "MENTOR_EA_SOURCE", ""),
            patch.object(bridge.tm, "MENTOR_CHART_TEMPLATE", ""),
            patch.object(bridge.tm.subprocess, "Popen"),
        ):
            launched, message = ENSURE_TERMINAL({
                "login": "123456",
                "password": "demo-password",
                "server": "DerivSVG-Server-02",
                "folder_path": str(terminal),
                "role": "mentor",
                "mentor_meta": {"mentor_id": "mentor-skud-01", "mentor_name": "SkuD"},
            })

        self.assertTrue(launched)
        self.assertNotIn("already running", message)
        target_config = terminal / "Config" / "common.ini"
        self.assertTrue(
            target_config.exists(),
            f"terminal returned {message!r}; master config exists: {config.exists()}",
        )
        self.assertIn(
            "WebRequestUrl=https://skud.toporapula.dev",
            target_config.read_text(encoding="utf-8"),
        )
        startup_configuration = (terminal / "startup.ini").read_text(encoding="utf-8")
        self.assertIn("[Common]\nLogin=123456", startup_configuration)
        self.assertIn(
            "[Experts]\nWebRequest=1\nWebRequestUrl=https://skud.toporapula.dev",
            startup_configuration,
        )

    def test_chart_discovery_prefers_named_mentor_profile(self):
        master = Path(self.temp_dir.name) / "chart-master"
        generic = master / "MQL5" / "Profiles" / "Charts" / "A-Old" / "chart01.chr"
        mentor = master / "MQL5" / "Profiles" / "Charts" / "Mentor" / "chart01.chr"
        generic.parent.mkdir(parents=True)
        mentor.parent.mkdir(parents=True)
        generic.write_text("SkuDTurboMentorEA", encoding="utf-8")
        mentor.write_text("SkuDTurboMentorEA", encoding="utf-8")

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)):
            result = bridge.tm._discover_chart_template("SkuDTurboMentorEA", "Mentor")

        self.assertEqual(result, str(mentor))

    def test_refresh_slot_from_master_replaces_stale_files(self):
        master = Path(self.temp_dir.name) / "refresh-master"
        slot = Path(self.temp_dir.name) / "refresh-slot"
        (master / "MQL5").mkdir(parents=True)
        (master / "terminal64.exe").write_text("exe", encoding="utf-8")
        (master / "startup.ini").write_text("[Common]\nLogin=111\n", encoding="utf-8")
        (master / "MQL5" / "options.txt").write_text("fresh options", encoding="utf-8")
        slot.mkdir(parents=True)
        (slot / "terminal64.exe").write_text("exe", encoding="utf-8")
        (slot / "startup.ini").write_text("[Common]\nLogin=222\n", encoding="utf-8")
        stale_chart = slot / "MQL5" / "Profiles" / "Charts" / "OldAccount"
        stale_chart.mkdir(parents=True)
        (stale_chart / "old.chr").write_text("old", encoding="utf-8")

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)):
            note = bridge.tm.refresh_slot_from_master(slot)

        self.assertEqual(note, "refreshed from master")
        self.assertEqual((slot / "MQL5" / "options.txt").read_text(encoding="utf-8"), "fresh options")
        self.assertFalse(stale_chart.exists())
        # The slot's own startup.ini is rewritten at launch; the master's never copied.
        self.assertEqual((slot / "startup.ini").read_text(encoding="utf-8"), "[Common]\nLogin=222\n")

    def test_refresh_slot_without_master_keeps_existing(self):
        slot = Path(self.temp_dir.name) / "refresh-nomaster"
        slot.mkdir(parents=True)
        (slot / "terminal64.exe").write_text("exe", encoding="utf-8")
        keep = slot / "keep.txt"
        keep.write_text("keep", encoding="utf-8")

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(Path(self.temp_dir.name) / "missing-master")):
            note = bridge.tm.refresh_slot_from_master(slot)

        self.assertIn("kept existing slot", note)
        self.assertTrue(keep.exists())

    def test_ensure_terminal_rebuilds_a_missing_slot(self):
        ensure_patch = next(
            p for p in self.patches
            if p.attribute == "ensure_terminal" and p.target is bridge.tm
        )
        real_ensure_terminal = ensure_patch.temp_original
        master = Path(self.temp_dir.name) / "rebuild-master"
        (master / "MQL5").mkdir(parents=True)
        (master / "terminal64.exe").write_text("exe", encoding="utf-8")
        slot = Path(self.temp_dir.name) / "rebuild-slot-missing"
        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)), \
             patch.object(bridge.tm, "running_logins", return_value=set()), \
             patch.object(bridge.tm, "sync_master_webrequest_settings",
                          return_value=(str(master / "Config" / "common.ini"), str(slot / "Config" / "common.ini"), {})), \
             patch.object(bridge.tm, "LAUNCH_STAGGER_SEC", 0), \
             patch.object(bridge.tm, "EA_SOURCE", ""), \
             patch.object(bridge.tm, "CHART_TEMPLATE", ""), \
             patch.object(bridge.tm.subprocess, "Popen") as popen:
            ok, message = real_ensure_terminal(
                {"login": "123456", "password": "secret", "server": "Deriv-Demo",
                 "folder_path": str(slot), "role": "student"})

        self.assertTrue(ok)
        self.assertTrue((slot / "terminal64.exe").exists())
        popen.assert_called_once()

    def test_ensure_terminal_skips_refresh_for_fresh_slots(self):
        ensure_patch = next(
            p for p in self.patches
            if p.attribute == "ensure_terminal" and p.target is bridge.tm
        )
        real_ensure_terminal = ensure_patch.temp_original
        assign_patch = next(
            p for p in self.patches
            if p.attribute == "assign_slot" and p.target is bridge.tm
        )
        real_assign_slot = assign_patch.temp_original
        master = Path(self.temp_dir.name) / "fresh-master"
        (master / "MQL5").mkdir(parents=True)
        (master / "terminal64.exe").write_text("exe", encoding="utf-8")
        terminals_dir = Path(self.temp_dir.name) / "fresh-terminals"
        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)), \
             patch.object(bridge.tm, "TERMINALS_DIR", terminals_dir):
            slot = real_assign_slot(set())

        with patch.object(bridge.tm, "TERMINAL_MASTER", str(master)), \
             patch.object(bridge.tm, "running_logins", return_value=set()), \
             patch.object(bridge.tm, "sync_master_webrequest_settings",
                          return_value=(str(master / "Config" / "common.ini"), str(slot / "Config" / "common.ini"), {})), \
             patch.object(bridge.tm, "LAUNCH_STAGGER_SEC", 0), \
             patch.object(bridge.tm, "EA_SOURCE", ""), \
             patch.object(bridge.tm, "CHART_TEMPLATE", ""), \
             patch.object(bridge.tm, "refresh_slot_from_master") as refresh, \
             patch.object(bridge.tm.subprocess, "Popen") as popen:
            ok, _message = real_ensure_terminal(
                {"login": "123456", "password": "secret", "server": "Deriv-Demo",
                 "folder_path": str(slot), "role": "student"})

        self.assertTrue(ok)
        refresh.assert_not_called()
        popen.assert_called_once()

    def test_ensure_terminal_does_not_duplicate_concurrent_launches(self):
        ensure_patch = next(
            p for p in self.patches
            if p.attribute == "ensure_terminal" and p.target is bridge.tm
        )
        real_ensure_terminal = ensure_patch.temp_original
        slot = Path(self.temp_dir.name) / "concurrent-slot"
        slot.mkdir()
        (slot / "terminal64.exe").write_text("exe", encoding="utf-8")
        account = {
            "login": "123456",
            "password": "secret",
            "server": "Deriv-Demo",
            "folder_path": str(slot),
            "role": "student",
        }
        launch_started = threading.Event()
        finish_launch = threading.Event()
        results = []

        def block_launch(*_args, **_kwargs):
            launch_started.set()
            if not finish_launch.wait(timeout=5):
                raise TimeoutError("test launch was not released")

        with patch.object(bridge.tm, "running_logins", return_value=set()), \
             patch.object(bridge.tm, "refresh_slot_from_master", return_value="unchanged"), \
             patch.object(bridge.tm, "sync_master_webrequest_settings", return_value=("source", "target", [])), \
             patch.object(bridge.tm, "LAUNCH_STAGGER_SEC", 0), \
             patch.object(bridge.tm, "EA_SOURCE", ""), \
             patch.object(bridge.tm, "CHART_TEMPLATE", ""), \
             patch.object(bridge.tm.subprocess, "Popen", side_effect=block_launch) as popen:
            first = threading.Thread(target=lambda: results.append(real_ensure_terminal(account)))
            first.start()
            self.assertTrue(launch_started.wait(timeout=5))
            second_result = real_ensure_terminal(account)
            finish_launch.set()
            first.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0][0])
        self.assertEqual(second_result, (True, "terminal launch already in progress"))
        popen.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
