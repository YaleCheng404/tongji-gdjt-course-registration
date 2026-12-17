#!/usr/bin/env python3
"""OpenWrt UCI bridge, SQLite ledger, procd daemon, RPCD backend, and session import CLI."""
import json
import os
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from gdjt_client import BASE_URL, GdjtClient, SessionExpired, parse_iso_timestamp, probe_connectivity
from session import (
    IdentityMismatchError,
    SessionImportError,
    atomic_write_json,
    import_session,
    load_session,
    redact_secrets,
    save_session,
    validate_session,
)

try:
    import pwd
except ImportError:
    pwd = None

MAX_IMPORT_BYTES = 65536
LEVEL_CODES = {"校级": "1", "院级": "2"}
TERMINAL_KEYWORDS = ("满", "已报名", "存在", "不能", "无权", "人脸", "超过", "频繁", "无效时间")

UCI_DEFAULTS = {
    "enabled": False,
    "mode": "observe",
    "campuses": ["嘉定"],
    "levels": ["院级"],
    "expected_student_id": "",
    "scan_interval": 60,
    "health_interval": 300,
    "workers": 4,
    "advance_prepare_seconds": 180,
    "retry_interval_seconds": 0.35,
    "max_retry": 200,
    "confirm_timeout_seconds": 20,
    "cooldown_seconds": 181,
    "base_url": BASE_URL,
}


def _as_int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(str(v).strip())))
    except (ValueError, TypeError):
        return default


def _as_float(v, default, lo, hi):
    try:
        return max(lo, min(hi, float(str(v).strip())))
    except (ValueError, TypeError):
        return default


def parse_uci_file(text):
    data, lists, in_main = {}, {}, False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tok = shlex.split(line, comments=True)
        except ValueError:
            continue
        if not tok:
            continue
        if tok[0] == "config":
            in_main = len(tok) > 1 and tok[1] == "gdjt" and (len(tok) < 3 or tok[2] == "main")
        elif in_main and tok[0] == "option" and len(tok) >= 3:
            data[tok[1]] = tok[2]
        elif in_main and tok[0] == "list" and len(tok) >= 3:
            lists.setdefault(tok[1], []).append(tok[2])
    data.update(lists)
    return data


def _normalize_uci(raw):
    def _split_list(val, default):
        if isinstance(val, str):
            items = [x.strip() for x in val.replace(",", " ").split() if x.strip()]
        elif isinstance(val, list):
            items = [str(x).strip() for x in val if str(x).strip()]
        else:
            items = []
        return items or list(default)

    mode = str(raw.get("mode", UCI_DEFAULTS["mode"])).strip().lower()
    base_url = str(raw.get("base_url") or UCI_DEFAULTS["base_url"]).strip().rstrip("/")
    return {
        "enabled": str(raw.get("enabled", "0")).strip().lower() in ("1", "true", "yes", "on"),
        "mode": mode if mode in ("observe", "active") else "observe",
        "campuses": _split_list(raw.get("campuses"), UCI_DEFAULTS["campuses"]),
        "levels": _split_list(raw.get("levels"), UCI_DEFAULTS["levels"]),
        "expected_student_id": str(raw.get("expected_student_id") or "").strip(),
        "scan_interval": _as_int(raw.get("scan_interval"), UCI_DEFAULTS["scan_interval"], 15, 3600),
        "health_interval": _as_int(raw.get("health_interval"), UCI_DEFAULTS["health_interval"], 60, 86400),
        "workers": _as_int(raw.get("workers"), UCI_DEFAULTS["workers"], 1, 8),
        "advance_prepare_seconds": _as_int(raw.get("advance_prepare_seconds"), UCI_DEFAULTS["advance_prepare_seconds"], 30, 600),
        "retry_interval_seconds": _as_float(raw.get("retry_interval_seconds"), UCI_DEFAULTS["retry_interval_seconds"], 0.05, 10.0),
        "max_retry": _as_int(raw.get("max_retry"), UCI_DEFAULTS["max_retry"], 1, 2000),
        "confirm_timeout_seconds": _as_int(raw.get("confirm_timeout_seconds"), UCI_DEFAULTS["confirm_timeout_seconds"], 1, 120),
        "cooldown_seconds": _as_int(raw.get("cooldown_seconds"), UCI_DEFAULTS["cooldown_seconds"], 1, 1800),
        "base_url": base_url if base_url.startswith(("http://", "https://")) else BASE_URL,
    }


def load_uci(uci_path=None):
    override = os.environ.get("GDJT_UCI_CONFIG")
    target = Path(uci_path or override or "/etc/config/gdjt")
    if not override and uci_path is None:
        try:
            proc = subprocess.run(["uci", "-q", "show", "gdjt"], capture_output=True, text=True, timeout=3)
            if proc.returncode == 0 and proc.stdout.strip():
                raw = {}
                for ln in proc.stdout.splitlines():
                    if ln.startswith("gdjt.main.") and "=" in ln:
                        k, v = ln.split("=", 1)
                        opt = k[10:]
                        toks = shlex.split(v)
                        raw[opt] = toks if opt in ("campuses", "levels") else (toks[0] if toks else "")
                return _normalize_uci(raw)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if target.exists():
        return _normalize_uci(parse_uci_file(target.read_text(encoding="utf-8")))
    return dict(UCI_DEFAULTS)


def classify_signup_error(msg: str) -> str:
    low = (msg or "").lower()
    if "冷却" in low:
        return "cooldown"
    return "terminal" if any(k in low for k in TERMINAL_KEYWORDS) else "retryable"


def campus_allowed(row, campuses):
    name = str(row.get("CampusCodeName", "")).strip().replace("校区", "")
    return name in {str(c).strip().replace("校区", "") for c in campuses}


def candidate(row, now=None, levels=("2",)):
    now = time.time() if now is None else now
    try:
        return (
            str(row.get("ClassLevel")) in levels
            and int(row.get("LectureHallStatus", 0)) in (1, 3)
            and parse_iso_timestamp(row["LectureTimeEnd"]) > now
            and parse_iso_timestamp(row["TimeSigningUp"]) > 0
        )
    except (ValueError, TypeError, KeyError):
        return False


def retry_delay(row, now=None):
    now = time.time() if now is None else now
    try:
        return 10 if parse_iso_timestamp(row["TimeSigningUp"]) - now <= 180 else 60
    except (KeyError, ValueError, TypeError):
        return 60


def qualification(client, did):
    r = client.set_credentials(did)
    code = (r.get("data") or {}).get("code")
    if r.get("state") == "success" and code:
        return "eligible", code
    msg = str(r.get("msg", ""))
    if any(x in msg for x in ("资格", "无权", "权限", "人脸", "超过报名次数", "超过报名上限")):
        return "ineligible", "school_denied_qualification"
    if "满" in msg:
        return "full", "capacity_full"
    return "retry", "credential_not_ready"


def attempt(client, row, sleep=time.sleep, confirm_attempts=20, campuses=("嘉定",), levels=("2",), retry_interval=0.35, max_retry=200, cooldown_seconds=181, advance_prepare_seconds=180):
    did = row["DataId"]
    d = client.get_lecture_detail(did)
    if d.get("state") != "success":
        return {"state": "retry", "reason": "detail_unavailable"}
    detail = d.get("data") or {}
    if detail.get("ClassLevel") is not None and str(detail["ClassLevel"]) not in levels:
        return {"state": "excluded", "reason": "level_not_selected"}
    if not str(detail.get("CampusCodeName") or "").strip():
        return {"state": "retry", "reason": "campus_temporarily_unavailable"}
    if not campus_allowed(detail, campuses):
        return {"state": "excluded", "reason": "campus_not_selected"}
    if detail.get("XSSigningUp"):
        return {"state": "won", "reason": "already_registered"}
    if str(detail.get("LectureHallStatus")) in ("2", "4"):
        return {"state": "full", "reason": "full_or_ended"}
    state, code = qualification(client, did)
    if state != "eligible":
        return {"state": state, "reason": code}
    opening = parse_iso_timestamp(detail.get("TimeSigningUp") or row["TimeSigningUp"])
    if opening - client.server_now() > max(advance_prepare_seconds + 10, 190):
        return {"state": "queued", "reason": "opening_changed", "opens_at": detail.get("TimeSigningUp")}
    while opening > client.server_now():
        sleep(min(0.2, max(0.01, opening - client.server_now())))
    for _ in range(max_retry):
        try:
            r = client.signup(code)
        except SessionExpired:
            raise
        except Exception:
            return {"state": "uncertain", "reason": "submission_network_unknown"}
        if r.get("state") == "success":
            break
        msg = str(r.get("msg", ""))
        kind = classify_signup_error(msg)
        if "资格" in msg:
            return {"state": "ineligible", "reason": "school_denied_qualification"}
        if kind == "cooldown":
            return {"state": "cooldown", "reason": "school_cooldown"}
        if kind == "terminal":
            if any(x in msg for x in ("已报名", "存在")):
                break
            return {"state": "full" if "满" in msg else "ineligible", "reason": "school_denied_submission"}
        sleep(retry_interval)
    else:
        return {"state": "retry", "reason": "submission_not_accepted"}
    for _ in range(confirm_attempts):
        try:
            r = client.get_signin_time(did)
        except Exception:
            return {"state": "uncertain", "reason": "confirmation_unavailable"}
        st = (r.get("data") or {}).get("state")
        if r.get("state") == "success" and st == 1:
            return {"state": "won", "reason": "school_confirmed"}
        if st == -1:
            return {"state": "retry", "reason": "school_confirmed_failure"}
        sleep(1)
    return {"state": "uncertain", "reason": "confirmation_pending"}


class Ledger:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("CREATE TABLE IF NOT EXISTS lectures (id TEXT PRIMARY KEY,row TEXT,state TEXT,reason TEXT,updated REAL,next_check REAL)")
        self.db.execute("UPDATE lectures SET state='uncertain',reason='restart_reconcile',next_check=0 WHERE state='inflight'")
        self.db.commit()

    def put(self, row, state, reason="", next_check=0):
        did = row["DataId"]
        row_json = json.dumps(row, ensure_ascii=False, sort_keys=True)
        prev = self.db.execute("SELECT row,state,reason,next_check FROM lectures WHERE id=?", (did,)).fetchone()
        if prev and prev[1] == state and prev[2] == reason and prev[0] == row_json and abs(float(prev[3] or 0) - float(next_check or 0)) < 1.0:
            return False
        self.db.execute("INSERT OR REPLACE INTO lectures VALUES (?,?,?,?,?,?)", (did, row_json, state, reason, time.time(), next_check))
        self.db.commit()
        return True

    def get(self, did):
        r = self.db.execute("SELECT row,state,reason,updated,next_check FROM lectures WHERE id=?", (did,)).fetchone()
        return dict(row=json.loads(r[0]), state=r[1], reason=r[2], updated=r[3], next_check=r[4]) if r else None

    def rows(self):
        return [dict(id=r[0], row=json.loads(r[1]), state=r[2], reason=r[3], updated=r[4], next_check=r[5]) for r in self.db.execute("SELECT * FROM lectures ORDER BY updated DESC")]

    def close(self):
        self.db.close()

    @staticmethod
    def read_ro(db_path):
        p = Path(db_path)
        if not p.exists():
            return []
        conn = None
        try:
            conn = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True, timeout=3)
            rows = conn.execute("SELECT id,row,state,reason,updated FROM lectures ORDER BY updated DESC LIMIT 200").fetchall()
        except sqlite3.Error:
            return []
        finally:
            if conn is not None:
                conn.close()
        out = []
        for did, r_str, st, reason, upd in rows:
            try:
                row = json.loads(r_str)
            except ValueError:
                row = {}
            out.append({
                "id": did,
                "title": row.get("Cathedra", ""),
                "level": row.get("ClassLevelName", ""),
                "opens_at": row.get("TimeSigningUp"),
                "ends_at": row.get("LectureTimeEnd"),
                "campus": row.get("CampusCodeName", ""),
                "venue": row.get("Venue", ""),
                "state": st,
                "reason": reason,
                "updated": upd,
            })
        return out


def _is_network_exc(exc):
    if isinstance(exc, (SessionExpired, IdentityMismatchError)):
        return False
    return isinstance(exc, (OSError, TimeoutError, socket.gaierror)) or type(exc).__name__ in ("URLError", "IncompleteRead", "RemoteDisconnected", "SSLError", "HTTPException")


class Runner:
    def __init__(self, persist_dir, runtime_dir, config_loader=load_uci, status_interval=15):
        self.persist_dir = Path(persist_dir)
        self.runtime_dir = Path(runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.session_path = self.persist_dir / "session.json"
        self.status_file = self.runtime_dir / "status.json"
        self.events_file = self.runtime_dir / "events.jsonl"
        self.session_lock = self.runtime_dir / ".session.lock"
        self.config_loader = config_loader
        self.status_interval = status_interval

        cfg = self.config_loader()
        self.execute = cfg["mode"] == "active"
        self.base_url = cfg["base_url"]
        self.campuses = list(cfg["campuses"])
        self.levels = tuple(LEVEL_CODES.get(x, x) for x in cfg["levels"]) or ("2",)
        self.expected_student_id = cfg["expected_student_id"]
        self.scan_interval = cfg["scan_interval"]
        self.health_interval = cfg["health_interval"]
        self.max_workers = cfg["workers"]
        self.advance_prepare_seconds = cfg["advance_prepare_seconds"]
        self.retry_interval_seconds = cfg["retry_interval_seconds"]
        self.max_retry = cfg["max_retry"]
        self.confirm_timeout_seconds = cfg["confirm_timeout_seconds"]
        self.cooldown_seconds = cfg["cooldown_seconds"]

        self.ledger = Ledger(self.persist_dir / "lectures.db")
        self.pool = ThreadPoolExecutor(max_workers=self.max_workers)
        self.auth_pool = ThreadPoolExecutor(max_workers=1)
        self.health_future = None
        self.futures = {}
        self.offset = 0.0
        self.last_scan = 0.0
        self.last_health = 0.0
        self.last_report = 0.0
        self._secrets = set()
        self._events = []
        self._last_sig = self._file_sig()
        self.status = {
            "host": socket.gethostname(),
            "running": True,
            "mode": cfg["mode"],
            "network": "unknown",
            "campus_reachable": None,
            "authentication": "unknown",
            "renewal_status": "not_checked",
            "scan": "not_started",
            "session_rotations": 0,
            "student_id": "",
            "student_name": "",
            "last_renewal_at": None,
        }
        self._sync_meta()

    def _file_sig(self):
        try:
            st = self.session_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _sync_meta(self):
        loaded = load_session(self.session_path)
        if not loaded:
            return {}
        sess = loaded["session"]
        for v in sess.values():
            if v:
                self._secrets.add(v)
        for k in ("student_id", "student_name"):
            if loaded.get(k):
                self.status[k] = loaded[k]
        if loaded.get("verified_at") or loaded.get("updated_at"):
            self.status["last_renewal_at"] = loaded.get("verified_at") or loaded.get("updated_at")
        return sess

    def record_event(self, kind, message):
        self._events.append({"ts": time.time(), "kind": kind, "message": redact_secrets(message, self._secrets)})
        self._events = self._events[-250:]
        try:
            tmp = self.events_file.with_suffix(".tmp")
            tmp.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in self._events) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.events_file)
        except OSError:
            pass

    def load_filter(self):
        cfg = self.config_loader()
        self.execute = cfg["mode"] == "active"
        self.status["mode"] = cfg["mode"]
        self.base_url = cfg["base_url"]
        self.campuses = list(cfg["campuses"])
        self.levels = tuple(LEVEL_CODES.get(x, x) for x in cfg["levels"]) or ("2",)
        self.expected_student_id = cfg["expected_student_id"]
        self.scan_interval = cfg["scan_interval"]
        self.health_interval = cfg["health_interval"]
        self.advance_prepare_seconds = cfg["advance_prepare_seconds"]
        self.retry_interval_seconds = cfg["retry_interval_seconds"]
        self.max_retry = cfg["max_retry"]
        self.confirm_timeout_seconds = cfg["confirm_timeout_seconds"]
        self.cooldown_seconds = cfg["cooldown_seconds"]

    def _on_cookie_rotated(self, old, new):
        self._secrets.update(v for v in list(old.values()) + list(new.values()) if v)
        if save_session(self.session_path, new, expected=old, lock_path=self.session_lock, metadata={"updated_at": time.time(), "source": "server_rotation"}):
            self.status["session_rotations"] = int(self.status.get("session_rotations", 0)) + 1
            self.record_event("session_rotated", "学校服务端更新了会话，已安全回写")

    def client(self):
        sess = self._sync_meta()
        sid = sess.get("pg_asp_session_id", "")
        if not sid:
            raise SessionExpired("缺少会话凭证")
        c = GdjtClient(sid, sess.get("pg_asp_weixin_code_id", ""), base_url=self.base_url)
        c.cookie_update_callback = self._on_cookie_rotated
        c.server_offset = self.offset
        return c

    def _health_probe(self, sess):
        res = validate_session(sess, expected_student_id=self.expected_student_id, base_url=self.base_url)
        if any(res["session"].get(k, "") != sess.get(k, "") for k in ("pg_asp_session_id", "pg_asp_weixin_code_id")):
            save_session(self.session_path, res["session"], expected=sess, lock_path=self.session_lock, metadata={"updated_at": res["verified_at"], "source": "server_rotation"})
        return res

    def reload_runtime(self):
        self.load_filter()
        self._sync_meta()
        self._last_sig = self._file_sig()
        self.last_health = 0.0
        self.last_scan = 0.0
        self.record_event("config_reloaded", "已重载配置与会话状态")

    def scan(self):
        self.load_filter()
        c = self.client()
        rows = {}
        for st in (1, 3):
            for page in range(1, 101):
                r = c.get_lecture_list(page=page, page_size=50, status=st)
                if r.get("state") != "success":
                    raise RuntimeError("list_not_authenticated")
                batch = (r.get("data") or {}).get("row", [])
                rows.update({x["DataId"]: x for x in batch})
                if len(batch) < 50:
                    break
        self.offset = c.server_offset
        now = time.time()
        self.status.update(scan="ok", network="online", campus_reachable=True, last_scan_at=now, discovered=len(rows))
        if self.status.get("authentication") in ("unknown", "expired", "missing"):
            self.status.update(authentication="valid", renewal_status="healthy")
        self.status.pop("error_type", None)

        for row in rows.values():
            if not candidate(row, now, self.levels):
                continue
            old = self.ledger.get(row["DataId"])
            if old and old["state"] in ("won", "inflight", "uncertain"):
                continue
            reopened = old and old["state"] == "full" and int(row.get("LectureHallStatus", 0)) == 1
            if old and old["next_check"] > now and not reopened:
                continue
            det = c.get_lecture_detail(row["DataId"])
            if det.get("state") != "success":
                continue
            dd = det.get("data") or {}
            for k in ("CampusCode", "CampusCodeName", "Venue", "LectureTimeEnd", "TimeSigningUp", "ClassLevel", "ClassLevelName", "LectureHallStatus"):
                if k in dd:
                    row[k] = dd[k]
            if not str(row.get("CampusCodeName") or "").strip():
                self.ledger.put(row, "retry", "campus_temporarily_unavailable", now + retry_delay(row, now))
            elif not campus_allowed(row, self.campuses):
                self.ledger.put(row, "excluded", "campus_not_selected", now + 3600)
            elif str(row.get("ClassLevel")) not in self.levels:
                self.ledger.put(row, "excluded", "level_not_selected", now + 3600)
            elif dd.get("XSSigningUp"):
                self.ledger.put(row, "won", "already_registered")
            elif not candidate(row, now, self.levels):
                st = "full" if str(row.get("LectureHallStatus")) in ("2", "4") else "excluded"
                self.ledger.put(row, st, "full_or_ended" if st == "full" else "no_longer_active", now + 60)
            else:
                try:
                    q_st, q_reason = qualification(c, row["DataId"])
                    self.ledger.put(row, "queued" if q_st == "eligible" else q_st, "" if q_st == "eligible" else q_reason, 0 if q_st == "eligible" else now + (3600 if q_st == "ineligible" else retry_delay(row, now)))
                except OSError as err:
                    self.ledger.put(row, "retry", f"qualification_{type(err).__name__}", now + retry_delay(row, now))

    def reconcile(self):
        now = time.time()
        for rec in self.ledger.rows():
            if rec["state"] != "uncertain" or rec["next_check"] > now:
                continue
            r = self.client().get_signin_time(rec["id"])
            st = (r.get("data") or {}).get("state")
            if r.get("state") == "success" and st == 1:
                self.ledger.put(rec["row"], "won", "school_confirmed_after_reconcile")
                self.record_event("booking_won", f"对账确认报名成功: {rec['row'].get('Cathedra', rec['id'])}")
            elif r.get("state") == "success" and st == -1:
                self.ledger.put(rec["row"], "retry", "school_confirmed_failure", now + 60)
            elif now - rec["updated"] > 300 and r.get("state") == "success" and st == 0:
                self.ledger.put(rec["row"], "retry", "school_confirmed_not_registered", now + 60)
            else:
                self.ledger.db.execute("UPDATE lectures SET next_check=? WHERE id=?", (now + 60, rec["id"]))
                self.ledger.db.commit()

    def schedule(self):
        if self.status.get("authentication") in ("expired", "missing", "identity_mismatch"):
            return
        now = time.time() + self.offset
        for rec in self.ledger.rows():
            if rec["state"] not in ("queued", "retry", "cooldown") or rec["id"] in self.futures:
                continue
            if not candidate(rec["row"], levels=self.levels):
                st = "full" if str(rec["row"].get("LectureHallStatus")) in ("2", "4") else "excluded"
                self.ledger.put(rec["row"], st, "full_or_ended" if st == "full" else "no_longer_active")
                continue
            if rec["next_check"] > time.time() or not campus_allowed(rec["row"], self.campuses):
                continue
            if parse_iso_timestamp(rec["row"]["TimeSigningUp"]) - now > self.advance_prepare_seconds:
                continue
            if self.execute:
                self.ledger.put(rec["row"], "inflight", "worker_started")
                self.futures[rec["id"]] = (self.pool.submit(self.work, rec["row"]), rec["row"])

    def work(self, row):
        try:
            return attempt(
                self.client(), row, campuses=self.campuses, levels=self.levels,
                confirm_attempts=self.confirm_timeout_seconds, retry_interval=self.retry_interval_seconds,
                max_retry=self.max_retry, cooldown_seconds=self.cooldown_seconds,
                advance_prepare_seconds=self.advance_prepare_seconds,
            )
        except SessionExpired:
            self.status.update(authentication="expired", renewal_status="needs_wechat_renewal", scan="error", error_type="SessionExpired")
            return {"state": "retry", "reason": "session_expired"}
        except Exception as e:
            return {"state": "retry", "reason": type(e).__name__}

    def complete(self):
        for did, (fut, row) in list(self.futures.items()):
            if not fut.done():
                continue
            try:
                res = fut.result()
                st = res["state"]
            except Exception as err:
                res, st = {"state": "uncertain", "reason": "worker_failed_" + type(err).__name__}, "uncertain"
            if res.get("opens_at"):
                row["TimeSigningUp"] = res["opens_at"]
            if st == "won":
                self.record_event("booking_won", f"报名成功: {row.get('Cathedra', did)}")
            delay = self.cooldown_seconds if st == "cooldown" else retry_delay(row)
            self.ledger.put(row, st, res.get("reason", ""), time.time() + delay)
            del self.futures[did]

    def snapshot(self):
        rows = self.ledger.rows()
        counts = {}
        upcoming = []
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
            if r["state"] in ("queued", "retry", "cooldown", "inflight") and campus_allowed(r["row"], self.campuses) and str(r["row"].get("ClassLevel")) in self.levels:
                try:
                    upcoming.append((parse_iso_timestamp(r["row"].get("TimeSigningUp")), r["row"].get("TimeSigningUp"), r["row"].get("Cathedra", "")))
                except ValueError:
                    pass
        upcoming.sort(key=lambda x: x[0])
        value = {
            **self.status,
            "checked_at": time.time(),
            "campuses": list(self.campuses),
            "levels": [k for k, v in LEVEL_CODES.items() if v in self.levels] or list(self.levels),
            "server_offset": round(float(self.offset), 3),
            "next_booking_at": upcoming[0][1] if upcoming else None,
            "next_booking_title": upcoming[0][2] if upcoming else "",
            "max_workers": self.max_workers,
            "counts": counts,
            "workers": len(self.futures),
            "lectures": [{
                "id": r["id"], "title": r["row"].get("Cathedra", ""), "level": r["row"].get("ClassLevelName", ""),
                "opens_at": r["row"].get("TimeSigningUp"), "ends_at": r["row"].get("LectureTimeEnd"),
                "campus": r["row"].get("CampusCodeName", ""), "venue": r["row"].get("Venue", ""),
                "state": r["state"], "reason": r["reason"], "updated": r["updated"],
            } for r in rows[:200]],
        }
        value = redact_secrets(value, self._secrets)
        atomic_write_json(self.status_file, value, mode=0o600)
        return value

    def tick(self):
        now = time.time()
        self.load_filter()
        self.complete()

        sig = self._file_sig()
        if sig != self._last_sig:
            self._last_sig = sig
            self._sync_meta()
            self.last_health = self.last_scan = 0.0
            self.record_event("session_file_updated", "检测到新授权文件，正在验证并恢复")

        if self.health_future and self.health_future.done():
            prev_auth = self.status.get("authentication")
            try:
                res = self.health_future.result()
                self.status.update(authentication="valid", network="online", campus_reachable=True,
                                   student_id=res.get("student_id", self.status["student_id"]),
                                   student_name=res.get("student_name", self.status["student_name"]))
                self.status["renewal_status"] = "verified" if prev_auth in ("expired", "missing", "identity_mismatch") else "healthy"
                if prev_auth in ("expired", "missing", "identity_mismatch"):
                    self.status["last_renewal_at"] = now
                    self.last_scan = 0.0
                    self.record_event("auth_recovered", "新会话验证通过，自动恢复服务运行")
            except SessionExpired:
                self.status.update(authentication="expired", renewal_status="needs_wechat_renewal")
                if prev_auth != "expired":
                    self.record_event("auth_expired", "会话明确失效，已暂停自动报名并等待微信续期")
            except IdentityMismatchError:
                self.status.update(authentication="identity_mismatch", renewal_status="identity_mismatch")
            except Exception as e:
                if _is_network_exc(e):
                    self.status.update(network="offline", campus_reachable=False, renewal_status="network_error")
                else:
                    self.status.update(authentication=type(e).__name__, renewal_status="error")
            self.health_future = None

        sess = self._sync_meta()
        if not sess.get("pg_asp_session_id"):
            if self.status.get("authentication") != "missing":
                self.status.update(authentication="missing", renewal_status="missing_session", scan="waiting_session")
                self.record_event("session_missing", "尚未导入讲堂会话，等待微信授权导入")
        elif self.health_future is None and (now - self.last_health >= self.health_interval):
            self.last_health = now
            self.health_future = self.auth_pool.submit(self._health_probe, sess)
            self.status["renewal_status"] = "in_progress"

        self.schedule()

        if sess.get("pg_asp_session_id") and (now - self.last_scan >= self.scan_interval):
            self.last_scan = now
            try:
                self.scan()
                self.reconcile()
            except SessionExpired:
                self.last_health = 0.0
                if self.status.get("authentication") != "expired":
                    self.record_event("auth_expired", "扫描接口返回会话失效，暂停报名并等待微信续期")
                self.status.update(scan="error", authentication="expired", renewal_status="needs_wechat_renewal", error_type="SessionExpired")
            except Exception as e:
                if _is_network_exc(e):
                    self.status.update(scan="error", network="offline", campus_reachable=False, error_type=type(e).__name__)
                    self.record_event("network_error", f"校园网异常({type(e).__name__})，保留原会话等待恢复")
                else:
                    self.status.update(scan="error", error_type=type(e).__name__)

        self.schedule()
        if now - self.last_report >= self.status_interval:
            self.last_report = now
            self.snapshot()

    def close(self):
        self.status["running"] = False
        try:
            self.snapshot()
        except Exception:
            pass
        self.auth_pool.shutdown(wait=True)
        self.pool.shutdown(wait=True)
        self.ledger.close()


def get_paths():
    persist = Path(os.environ.get("GDJT_PERSIST_DIR", "/etc/gdjt"))
    runtime = Path(os.environ.get("GDJT_RUNTIME_DIR", "/var/run/gdjt"))
    return {
        "persist_dir": persist, "runtime_dir": runtime,
        "session_file": persist / "session.json", "session_backup": persist / "session.json.bak",
        "db_file": persist / "lectures.db", "status_file": runtime / "status.json",
        "events_file": runtime / "events.jsonl", "pid_file": runtime / "daemon.pid",
    }


def _service_owner():
    if pwd is None:
        return None
    try:
        pw = pwd.getpwnam("gdjt")
        return (pw.pw_uid, pw.pw_gid)
    except KeyError:
        return None


def _daemon_pid(paths):
    try:
        pid = int(paths["pid_file"].read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def _signal_daemon(paths, sig_name):
    pid = _daemon_pid(paths)
    sig = getattr(signal, sig_name, None)
    if pid and sig:
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            pass
    return False


def _read_status(paths, cfg):
    data = {}
    if paths["status_file"].exists():
        try:
            data = json.loads(paths["status_file"].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    sess = load_session(paths["session_file"])
    has_sess = bool(sess and sess["session"].get("pg_asp_session_id"))
    data.setdefault("mode", cfg["mode"])
    data.setdefault("campuses", cfg["campuses"])
    data.setdefault("levels", cfg["levels"])
    data.setdefault("scan", "not_started")
    data.setdefault("network", "unknown")
    data.setdefault("authentication", "unknown" if has_sess else "missing")
    data.setdefault("renewal_status", "not_checked" if has_sess else "missing_session")
    if sess:
        data.setdefault("student_id", sess.get("student_id", ""))
        data.setdefault("student_name", sess.get("student_name", ""))
        data.setdefault("last_renewal_at", sess.get("verified_at") or sess.get("updated_at"))
    data.update(enabled=bool(cfg["enabled"]), running=bool(_daemon_pid(paths)), has_session=has_sess, max_workers=cfg["workers"], expected_student_id=cfg["expected_student_id"])
    return redact_secrets(data)


def _read_logs(paths, limit=120):
    entries = []
    if paths["events_file"].exists():
        for ln in paths["events_file"].read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            if ln.strip():
                try:
                    entries.append(redact_secrets(json.loads(ln)))
                except ValueError:
                    entries.append({"ts": 0, "kind": "raw", "message": redact_secrets(ln)})
    text = "\n".join(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e['ts'])) if e.get('ts') else '-'}] [{e.get('kind', 'info')}] {e.get('message', '')}" for e in entries)
    return {"entries": entries, "text": text}


def perform_check_session(paths, cfg):
    conn = probe_connectivity(base_url=cfg["base_url"], timeout=8)
    sess_meta = load_session(paths["session_file"])
    sess = (sess_meta or {}).get("session") or {}
    if not sess.get("pg_asp_session_id"):
        return {"ok": False, "authentication": "missing", "renewal_status": "missing_session", "campus_reachable": conn.get("reachable", False), "network": "online" if conn.get("reachable") else "offline", "message": "尚未导入讲堂会话，请在登录管理页面上传或使用 Windows 续期助手同步。"}
    if not conn.get("reachable"):
        return {"ok": False, "authentication": "unknown", "renewal_status": "network_error", "campus_reachable": False, "network": "offline", "message": "无法连接同济高等讲堂服务器，请检查路由器校园网连通性（原有会话已保留）。"}
    try:
        res = validate_session(sess, expected_student_id=cfg["expected_student_id"], base_url=cfg["base_url"], timeout=12)
        rotated = any(res["session"].get(k, "") != sess.get(k, "") for k in ("pg_asp_session_id", "pg_asp_weixin_code_id"))
        if rotated or (not (sess_meta or {}).get("student_id") and res.get("student_id")):
            save_session(paths["session_file"], res["session"], expected=sess, lock_path=paths["runtime_dir"] / ".session.lock", metadata={"updated_at": res["verified_at"], "verified_at": res["verified_at"], "student_id": res["student_id"], "student_name": res["student_name"], "source": "health_check"}, owner=_service_owner())
            if rotated:
                _signal_daemon(paths, "SIGHUP")
        return {"ok": True, "authentication": "valid", "renewal_status": "verified", "campus_reachable": True, "network": "online", "student_id": res["student_id"], "student_name": res["student_name"], "verified_at": res["verified_at"], "message": "会话有效，身份与业务接口验证通过。"}
    except IdentityMismatchError as exc:
        return {"ok": False, "authentication": "identity_mismatch", "renewal_status": "identity_mismatch", "campus_reachable": True, "network": "online", "message": str(exc)}
    except SessionExpired:
        return {"ok": False, "authentication": "expired", "renewal_status": "needs_wechat_renewal", "campus_reachable": True, "network": "online", "message": "讲堂会话已过期，请使用 Windows 续期助手重新微信授权。"}
    except Exception as exc:
        return {"ok": False, "authentication": "unknown", "renewal_status": "network_error", "campus_reachable": conn.get("reachable", False), "network": "offline", "message": f"会话校验异常: {type(exc).__name__}"}


def run_daemon():
    paths = get_paths()
    paths["persist_dir"].mkdir(parents=True, exist_ok=True)
    paths["runtime_dir"].mkdir(parents=True, exist_ok=True)
    paths["pid_file"].write_text(f"{os.getpid()}\n", encoding="utf-8")

    flags = {"stop": False, "reload": False, "scan": False}
    signal.signal(signal.SIGTERM, lambda *_: flags.__setitem__("stop", True))
    signal.signal(signal.SIGINT, lambda *_: flags.__setitem__("stop", True))
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, lambda *_: flags.__setitem__("reload", True))
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, lambda *_: flags.__setitem__("scan", True))

    runner = Runner(paths["persist_dir"], paths["runtime_dir"])
    runner.record_event("daemon_started", f"服务已启动，当前模式: {runner.status['mode']}，线程上限: {runner.max_workers}")
    try:
        while not flags["stop"]:
            if flags["reload"]:
                flags["reload"] = False
                runner.reload_runtime()
            if flags["scan"]:
                flags["scan"] = False
                runner.last_scan = 0.0
                runner.record_event("scan_requested", "收到手动立即扫描请求")
            runner.tick()
            time.sleep(1)
    finally:
        runner.close()
        paths["pid_file"].unlink(missing_ok=True)
    return 0


def import_from_text(raw_text, paths=None, cfg=None, source="ssh_import"):
    paths = paths or get_paths()
    cfg = cfg or load_uci()
    if len(raw_text.encode("utf-8", "replace")) > MAX_IMPORT_BYTES:
        raise SessionImportError("导入内容超过 64KB 限制", code="invalid_payload")
    res = import_session(paths["session_file"], raw_text, expected_student_id=cfg["expected_student_id"], base_url=cfg["base_url"], lock_path=paths["runtime_dir"] / ".session.lock", backup_path=paths["session_backup"], owner=_service_owner(), source=source)
    res["daemon_notified"] = _signal_daemon(paths, "SIGHUP")
    return redact_secrets(res)


def cli_import_session(stdin_stream=None):
    raw_text = (stdin_stream or sys.stdin).read(MAX_IMPORT_BYTES + 1)
    try:
        print(json.dumps(import_from_text(raw_text, source="ssh_import"), ensure_ascii=False))
        return 0
    except SessionImportError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "internal_error", "message": f"导入失败: {type(exc).__name__}"}, ensure_ascii=False))
        return 1


def handle_rpc(method, stdin_text=""):
    paths, cfg = get_paths(), load_uci()
    if method == "status":
        return _read_status(paths, cfg)
    if method == "lectures":
        st = _read_status(paths, cfg)
        return {"lectures": st.get("lectures") if st.get("lectures") is not None else Ledger.read_ro(paths["db_file"]), "counts": st.get("counts", {})}
    if method == "records":
        return {"records": Ledger.read_ro(paths["db_file"])}
    if method == "logs":
        return _read_logs(paths)
    if method == "check_session":
        return redact_secrets(perform_check_session(paths, cfg))
    if method == "scan_now":
        ok = _signal_daemon(paths, "SIGUSR1")
        return {"ok": ok, "result": "accepted" if ok else "stopped", "message": "已通知后台立即扫描" if ok else "服务未运行，请先启用并保存服务"}
    if method == "import_session":
        obj = json.loads(stdin_text) if stdin_text.strip() else {}
        inner = obj["payload"] if isinstance(obj, dict) and "payload" in obj else obj
        try:
            return import_from_text(json.dumps(inner, ensure_ascii=False) if isinstance(inner, dict) else str(inner), paths=paths, cfg=cfg, source="luci_import")
        except SessionImportError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
    raise ValueError(f"unknown rpc method: {method}")


def cli_ctl(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    paths, cfg = get_paths(), load_uci()
    if cmd == "status":
        print(json.dumps(_read_status(paths, cfg), ensure_ascii=False, indent=2))
    elif cmd == "check-json":
        print(json.dumps(redact_secrets({**_read_status(paths, cfg), "check": perform_check_session(paths, cfg)}), ensure_ascii=False))
    elif cmd == "scan-now":
        print(json.dumps(handle_rpc("scan_now"), ensure_ascii=False))
    elif cmd == "logs":
        print(json.dumps(_read_logs(paths), ensure_ascii=False, indent=2))
    else:
        print("Usage: gdjt-ctl <status|check-json|scan-now|logs>", file=sys.stderr)
        return 2
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["daemon"]:
        return run_daemon()
    if args[:1] == ["import"]:
        return cli_import_session()
    if args[:1] == ["rpc"] and len(args) >= 2:
        stdin_text = sys.stdin.read(MAX_IMPORT_BYTES + 1) if args[1] == "import_session" else ""
        try:
            print(json.dumps(handle_rpc(args[1], stdin_text=stdin_text), ensure_ascii=False))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False))
            return 1
    return cli_ctl(args[1:] if args[:1] == ["ctl"] else args)


if __name__ == "__main__":
    raise SystemExit(main())
