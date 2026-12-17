import json
import tempfile
import threading
import time
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

from gdjt_client import GdjtClient, SessionExpired, parse_iso_timestamp
from gdjt_service import (
    Ledger,
    Runner,
    attempt,
    campus_allowed,
    candidate,
    classify_signup_error,
    qualification,
)
from session import import_session, redact_secrets, save_session


class CoreClientTests(unittest.TestCase):
    def test_iso_timestamps_including_seven_digit_fractions(self):
        t7 = parse_iso_timestamp("2026-09-28T19:43:47.8717089+08:00")
        t6 = parse_iso_timestamp("2026-09-28T19:43:47.871708+08:00")
        tz = parse_iso_timestamp("2026-09-28T11:43:47Z")
        tn = parse_iso_timestamp("2026-09-28T19:43:47")
        self.assertAlmostEqual(t7, t6, places=5)
        self.assertAlmostEqual(tz, tn, places=5)
        with self.assertRaises(ValueError):
            parse_iso_timestamp("invalid")

    def test_error_classification_and_cookie_rotation(self):
        self.assertEqual(classify_signup_error("报名失败！该讲座已报满！"), "terminal")
        self.assertEqual(classify_signup_error("冷却时间内不能报名"), "cooldown")
        self.assertEqual(classify_signup_error("报名失败！未在有效报名时间内报名！"), "retryable")

        c = GdjtClient("old", "wx")
        seen = []
        c.cookie_update_callback = lambda old, new: seen.append((old, new))
        headers = Message()
        headers.add_header("Set-Cookie", "PG.ASP.Session.ID=rotated; Path=/")
        c._accept_response_cookies(headers)
        self.assertEqual(c._cookie_header(), "PG.ASP.Session.ID=rotated; PG.ASP.WeiXinCode.ID=wx")
        self.assertEqual(seen[0][1]["pg_asp_session_id"], "rotated")

    def test_candidate_campus_and_attempt_rules(self):
        row = {
            "DataId": "x",
            "ClassLevel": "2",
            "LectureHallStatus": 3,
            "CampusCodeName": "嘉定校区",
            "LectureTimeEnd": "2035-01-01T10:00:00+08:00",
            "TimeSigningUp": "2020-01-01T10:00:00+08:00",
        }
        self.assertTrue(candidate(row, now=1700000000))
        self.assertFalse(candidate({**row, "ClassLevel": "3"}, now=1700000000))
        self.assertTrue(campus_allowed(row, ["嘉定"]))
        self.assertFalse(campus_allowed({"CampusCodeName": "四平路校区", "Venue": "嘉定楼"}, ["嘉定"]))

        class Fake:
            def __init__(self, eligible=True, existing=False, confirm=1, campus="嘉定校区"):
                self.eligible, self.existing, self.confirm, self.campus, self.posts = eligible, existing, confirm, campus, 0

            def get_lecture_detail(self, did):
                return {"state": "success", "data": {"TimeSigningUp": "2000-01-01T00:00:00", "LectureHallStatus": 1, "CampusCodeName": self.campus, "XSSigningUp": "1" if self.existing else None}}

            def set_credentials(self, did):
                return {"state": "success", "data": {"code": "mock"}} if self.eligible else {"state": "fail", "msg": "无报名资格"}

            def signup(self, code):
                self.posts += 1
                return {"state": "success"}

            def get_signin_time(self, did):
                return {"state": "success", "data": {"state": self.confirm}}

            def server_now(self):
                return 2000000000

        c_siping = Fake(campus="四平路校区")
        self.assertEqual(attempt(c_siping, row, sleep=lambda _: None)["state"], "excluded")
        self.assertEqual(c_siping.posts, 0)

        c_inel = Fake(eligible=False)
        self.assertEqual(attempt(c_inel, row, sleep=lambda _: None)["state"], "ineligible")
        self.assertEqual(c_inel.posts, 0)

        c_dup = Fake(existing=True)
        self.assertEqual(attempt(c_dup, row, sleep=lambda _: None)["state"], "won")
        self.assertEqual(c_dup.posts, 0)

        c_unc = Fake(confirm=0)
        self.assertEqual(attempt(c_unc, row, sleep=lambda _: None, confirm_attempts=1)["state"], "uncertain")
        self.assertEqual(c_unc.posts, 1)

        class BeforeOpen:
            def set_credentials(self, did):
                return {"state": "fail", "msg": "报名尚未开始"}

        self.assertEqual(qualification(BeforeOpen(), "x")[0], "retry")


class RouterStateMachineTests(unittest.TestCase):
    def _runner(self, mode="active", with_session=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        persist, run = p / "persist", p / "run"
        persist.mkdir(parents=True)
        if with_session:
            (persist / "session.json").write_text(json.dumps({"session": {"pg_asp_session_id": "SID_1", "pg_asp_weixin_code_id": "WX_1"}}), encoding="utf-8")
        cfg = {
            "enabled": True, "mode": mode, "campuses": ["嘉定"], "levels": ["院级"],
            "expected_student_id": "", "scan_interval": 60, "health_interval": 300,
            "workers": 4, "advance_prepare_seconds": 180, "retry_interval_seconds": 0.05,
            "max_retry": 20, "confirm_timeout_seconds": 1, "cooldown_seconds": 181,
            "base_url": "https://lecture.tongji.edu.cn",
        }
        r = Runner(persist, run, config_loader=lambda: cfg)
        self.addCleanup(r.close)
        return r, persist

    def test_missing_session_and_cas_and_redaction(self):
        r, persist = self._runner(mode="observe", with_session=False)
        r.tick()
        self.assertEqual(r.status["authentication"], "missing")
        self.assertEqual(r.max_workers, 4)

        sess_file = persist / "session.json"
        save_session(sess_file, {"pg_asp_session_id": "S1", "pg_asp_weixin_code_id": "W1"}, lock_path=r.session_lock)
        self.assertTrue(save_session(sess_file, {"pg_asp_session_id": "S2"}, expected={"pg_asp_session_id": "S1"}, lock_path=r.session_lock))
        self.assertFalse(save_session(sess_file, {"pg_asp_session_id": "STALE"}, expected={"pg_asp_session_id": "S1"}, lock_path=r.session_lock))

        masked = json.dumps(redact_secrets({"session": {"pg_asp_session_id": "TOP_SECRET"}, "msg": "PG.ASP.Session.ID=TOP_SECRET"}, ["TOP_SECRET"]))
        self.assertNotIn("TOP_SECRET", masked)

    def test_network_outage_preserves_session_and_expiry_pauses_then_resumes(self):
        r, persist = self._runner(mode="active", with_session=True)
        r.status["authentication"] = "valid"
        r.last_health = time.time()
        r.last_scan = 0
        with patch.object(r, "scan", side_effect=URLError("offline")):
            r.tick()
        self.assertEqual(r.status["network"], "offline")
        self.assertEqual(r.status["authentication"], "valid")
        self.assertEqual(json.loads((persist / "session.json").read_text())["session"]["pg_asp_session_id"], "SID_1")

        # Explicit expiry pauses booking
        r.last_scan = 0
        with patch.object(r, "scan", side_effect=SessionExpired("expired")):
            r.tick()
        self.assertEqual(r.status["authentication"], "expired")

        row = {"DataId": "lec-1", "Cathedra": "Test", "ClassLevel": "2", "LectureHallStatus": 1, "CampusCodeName": "嘉定校区", "LectureTimeEnd": "2035-01-01T10:00:00+08:00", "TimeSigningUp": "2020-01-01T10:00:00+08:00"}
        r.ledger.put(row, "queued")
        r.last_scan = time.time()
        with patch("gdjt_service.validate_session", side_effect=SessionExpired("expired")):
            r.tick()
            if r.health_future:
                try:
                    r.health_future.result(timeout=2)
                except SessionExpired:
                    pass
            r.tick()
        self.assertFalse(r.futures)

        # New session resumes execution
        save_session(persist / "session.json", {"pg_asp_session_id": "SID_NEW", "pg_asp_weixin_code_id": "WX_NEW"}, lock_path=r.session_lock)
        with patch("gdjt_service.validate_session", return_value={"session": {"pg_asp_session_id": "SID_NEW", "pg_asp_weixin_code_id": "WX_NEW"}, "student_id": "2512345", "student_name": "张三", "verified_at": time.time()}), patch.object(r, "scan"), patch.object(r, "reconcile"), patch.object(r, "work", return_value={"state": "won", "reason": "school_confirmed"}):
            r.tick()
            if r.health_future:
                r.health_future.result(timeout=2)
            r.tick()
        self.assertEqual(r.status["authentication"], "valid")
        self.assertIn("lec-1", r.futures)
        r.futures["lec-1"][0].result(timeout=2)
        r.complete()
        self.assertEqual(r.ledger.get("lec-1")["state"], "won")


class MockSchoolE2ETests(unittest.TestCase):
    def setUp(self):
        self.state = {"valid_sid": "E2E_SID", "student_id": "2512345", "full_reopen": False, "signup_calls": {}, "confirmed": {}}
        parent = self

        class Handler(BaseHTTPRequestHandler):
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

            def _fields(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)).decode("utf-8", "replace")
                out = {}
                for chunk in body.split("----pybotboundary"):
                    if 'name="' in chunk:
                        out[chunk.split('name="', 1)[1].split('"', 1)[0]] = chunk.split("\r\n\r\n", 1)[1].rstrip("\r\n-")
                return out

            def do_GET(self):
                u = urlparse(self.path)
                if self._sid() != parent.state["valid_sid"]:
                    return self._reply({"state": "fail", "msg": "未登录或者登录超时。"})
                if "/StudentInfo" in u.path:
                    return self._reply({"state": "success", "data": {"StudentId": parent.state["student_id"], "StudentName": "张同学"}})
                if "/GetLectureHallNum" in u.path:
                    return self._reply({"state": "success", "data": {"num": 1}})
                if "/GetLectureHallList" in u.path:
                    rows = []
                    if parse_qs(u.query).get("status", ["0"])[0] in ("0", "1"):
                        for did, title, campus in [("jiading-1", "嘉定讲座", "嘉定校区"), ("siping-1", "四平路讲座", "四平路校区")]:
                            rows.append({"DataId": did, "Cathedra": title, "ClassLevel": "2", "ClassLevelName": "院级", "LectureHallStatus": 1, "CampusCodeName": campus, "LectureTimeEnd": "2030-01-01T20:00:00.0000000+08:00", "TimeSigningUp": "2020-01-01T10:00:00.0000000+08:00"})
                        if parent.state["full_reopen"]:
                            rows.append({"DataId": "reopen-1", "Cathedra": "捡漏讲座", "ClassLevel": "2", "ClassLevelName": "院级", "LectureHallStatus": 1, "CampusCodeName": "嘉定校区", "LectureTimeEnd": "2030-01-01T20:00:00.0000000+08:00", "TimeSigningUp": "2020-01-01T10:00:00.0000000+08:00"})
                    return self._reply({"state": "success", "data": {"nowtime": "2026-09-28T19:43:47.8717089+08:00", "row": rows}})
                if "/GetLectureHall" in u.path:
                    did = parse_qs(u.query).get("DataId", [""])[0]
                    return self._reply({"state": "success", "data": {"DataId": did, "CampusCodeName": "四平路校区" if did == "siping-1" else "嘉定校区", "ClassLevel": "2", "ClassLevelName": "院级", "LectureHallStatus": 1, "LectureTimeEnd": "2030-01-01T20:00:00.0000000+08:00", "TimeSigningUp": "2020-01-01T10:00:00.0000000+08:00"}})

            def do_POST(self):
                if self._sid() != parent.state["valid_sid"]:
                    return self._reply({"state": "fail", "msg": "未登录或者登录超时。"})
                fields = self._fields()
                if "/SetCredentials" in self.path:
                    return self._reply({"state": "success", "data": {"code": "code-" + fields["dataId"], "time": "2026-09-28T19:43:47.8717089+08:00"}})
                if "/SginInLectureHallCredentials" in self.path:
                    did = fields["code"].replace("code-", "")
                    parent.state["signup_calls"][did] = parent.state["signup_calls"].get(did, 0) + 1
                    parent.state["confirmed"][did] = 1
                    return self._reply({"state": "success"})
                if "/GetSginInTime" in self.path:
                    return self._reply({"state": "success", "data": {"state": parent.state["confirmed"].get(fields["dataId"], 0)}})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_e2e_filter_book_reconcile_and_reopen(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t)
            persist, run = p / "etc", p / "run"
            import_session(persist / "session.json", json.dumps({"session": {"pg_asp_session_id": "E2E_SID", "pg_asp_weixin_code_id": "WX"}}), expected_student_id="2512345", base_url=self.base_url, lock_path=run / ".session.lock")
            l0 = Ledger(persist / "lectures.db")
            l0.put({"DataId": "reopen-1", "CampusCodeName": "嘉定校区", "ClassLevel": "2"}, "full", "capacity_full", next_check=time.time() + 3600)
            l0.put({"DataId": "crash-won", "CampusCodeName": "嘉定校区", "ClassLevel": "2"}, "inflight", "worker_started")
            l0.close()
            self.state["confirmed"]["crash-won"] = 1

            cfg = {"enabled": True, "mode": "active", "campuses": ["嘉定"], "levels": ["院级"], "expected_student_id": "2512345", "scan_interval": 15, "health_interval": 60, "workers": 4, "advance_prepare_seconds": 180, "retry_interval_seconds": 0.05, "max_retry": 20, "confirm_timeout_seconds": 1, "cooldown_seconds": 181, "base_url": self.base_url}
            r = Runner(persist, run, config_loader=lambda: cfg, status_interval=5)
            try:
                r.tick()
                for _ in range(40):
                    if not r.futures:
                        break
                    time.sleep(0.05)
                r.complete()
                snap = r.snapshot()
                self.assertEqual(r.ledger.get("jiading-1")["state"], "won")
                self.assertEqual(r.ledger.get("siping-1")["state"], "excluded")
                self.assertEqual(r.ledger.get("crash-won")["state"], "won")
                self.assertEqual(self.state["signup_calls"].get("crash-won", 0), 0)
                self.assertNotIn("E2E_SID", json.dumps(snap))

                self.state["full_reopen"] = True
                r.last_scan = 0
                r.tick()
                for _ in range(40):
                    if not r.futures:
                        break
                    time.sleep(0.05)
                r.complete()
                self.assertEqual(r.ledger.get("reopen-1")["state"], "won")
            finally:
                r.close()
