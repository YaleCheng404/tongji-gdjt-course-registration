import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import gdjt_service


class UciAndPluginTests(unittest.TestCase):
    def setUp(self):
        self.state = {"valid_sid": "GOOD_SID_1", "student_id": "2512345", "expired": False}
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            def _reply(self, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _sid(self):
                for part in self.headers.get("Cookie", "").split(";"):
                    if part.strip().startswith("PG.ASP.Session.ID="):
                        return part.strip().split("=", 1)[1]
                return ""

            def do_GET(self):
                if parent.state["expired"] or self._sid() != parent.state["valid_sid"]:
                    return self._reply({"state": "fail", "msg": "未登录或登录失效"})
                if "/StudentInfo" in self.path:
                    return self._reply({"state": "success", "data": {"StudentId": parent.state["student_id"], "StudentName": "王同学"}})
                if "/GetLectureHallNum" in self.path:
                    return self._reply({"state": "success", "data": {"num": 0}})
                if "/GetLectureHallList" in self.path:
                    return self._reply({"state": "success", "data": {"nowtime": "2026-09-28T19:43:47.8717089+08:00", "row": []}})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_uci_parsing_import_and_ro_records(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            persist, runtime = tmp / "etc/gdjt", tmp / "var/run/gdjt"
            uci_path = tmp / "gdjt.uci"
            uci_path.write_text(
                "config gdjt 'main'\n"
                "\toption enabled '1'\n"
                "\toption mode 'observe'\n"
                "\tlist campuses '嘉定'\n"
                "\tlist campuses '四平路'\n"
                "\tlist levels '校级'\n"
                "\toption workers '4'\n"
                "\toption expected_student_id '2512345'\n"
                f"\toption base_url '{self.base_url}'\n",
                encoding="utf-8",
            )
            cfg = gdjt_service.load_uci(uci_path)
            self.assertEqual(cfg["campuses"], ["嘉定", "四平路"])
            self.assertEqual(cfg["levels"], ["校级"])
            self.assertEqual(cfg["workers"], 4)

            env = {"GDJT_PERSIST_DIR": str(persist), "GDJT_RUNTIME_DIR": str(runtime), "GDJT_UCI_CONFIG": str(uci_path)}
            with patch.dict(os.environ, env):
                # 1. Import valid session via stdin
                self.assertEqual(gdjt_service.cli_import_session(StringIO(json.dumps({"session": {"pg_asp_session_id": "GOOD_SID_1", "pg_asp_weixin_code_id": "GOOD_WX_1"}}))), 0)
                self.assertTrue((persist / "session.json").exists())
                if os.name == "posix":
                    self.assertEqual((persist / "session.json").stat().st_mode & 0o777, 0o600)

                # 2. Reject mismatched identity and preserve existing session
                self.state.update(valid_sid="OTHER_SID", student_id="9999999")
                self.assertEqual(gdjt_service.cli_import_session(StringIO(json.dumps({"session": {"pg_asp_session_id": "OTHER_SID"}}))), 2)
                self.assertEqual(json.loads((persist / "session.json").read_text())["session"]["pg_asp_session_id"], "GOOD_SID_1")

                # 3. Reject invalid JSON
                self.assertEqual(gdjt_service.cli_import_session(StringIO("{bad")), 2)

                # 4. RPC status/check_session never leak cookies
                self.state.update(valid_sid="GOOD_SID_1", student_id="2512345")
                chk = gdjt_service.handle_rpc("check_session")
                self.assertTrue(chk["ok"])
                st = gdjt_service.handle_rpc("status")
                self.assertTrue(st["has_session"])
                self.assertNotIn("GOOD_SID_1", json.dumps([chk, st]))
                self.assertNotIn("GOOD_WX_1", json.dumps([chk, st]))

                # 5. Read-only records query must not mutate inflight rows in SQLite
                ledger = gdjt_service.Ledger(persist / "lectures.db")
                ledger.put({"DataId": "inflight-1", "Cathedra": "测试讲座"}, "inflight", "worker_started")
                ledger.close()
                rec = gdjt_service.handle_rpc("records")
                self.assertEqual(rec["records"][0]["state"], "inflight")
                conn = sqlite3.connect(persist / "lectures.db")
                try:
                    self.assertEqual(conn.execute("SELECT state FROM lectures WHERE id='inflight-1'").fetchone()[0], "inflight")
                finally:
                    conn.close()
