"""Atomic session storage, validation, CAS rotation protection, and secret redaction."""
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

from gdjt_client import BASE_URL, GdjtClient, SessionExpired

SESSION_KEYS = ("pg_asp_session_id", "pg_asp_weixin_code_id")
_SECRET_PATTERNS = (
    (re.compile(r"(PG\.ASP\.Session\.ID=)[^;\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(PG\.ASP\.WeiXinCode\.ID=)[^;\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"([\"']pg_asp_session_id[\"']\s*:\s*[\"'])[^\"']+([\"'])"), r"\1[REDACTED]\2"),
    (re.compile(r"([\"']pg_asp_weixin_code_id[\"']\s*:\s*[\"'])[^\"']+([\"'])"), r"\1[REDACTED]\2"),
    (re.compile(r"(?im)^(Cookie|Set-Cookie):\s*.*$"), r"\1: [REDACTED]"),
)


class IdentityMismatchError(RuntimeError):
    code = "identity_mismatch"


class SessionImportError(RuntimeError):
    def __init__(self, message, code="invalid_payload"):
        super().__init__(message)
        self.code = code


@contextmanager
def locked_file(lock_path):
    lock_file = Path(lock_path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _clean_cookie(name, value, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    cleaned = value.strip()
    if required and not cleaned:
        raise ValueError(f"missing {name}")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", ";")) or len(cleaned) > 1024:
        raise ValueError(f"invalid {name}")
    return cleaned


def parse_candidate(raw_data):
    if isinstance(raw_data, (bytes, bytearray)):
        raw_data = raw_data.decode("utf-8", "strict")
    if isinstance(raw_data, str):
        raw_data = json.loads(raw_data)
    if not isinstance(raw_data, dict):
        raise ValueError("candidate must be a JSON object")
    sess = raw_data.get("session") if isinstance(raw_data.get("session"), dict) else raw_data
    if not isinstance(sess, dict):
        raise ValueError("missing session object")
    return {
        "pg_asp_session_id": _clean_cookie("pg_asp_session_id", sess.get("pg_asp_session_id"), required=True),
        "pg_asp_weixin_code_id": _clean_cookie("pg_asp_weixin_code_id", sess.get("pg_asp_weixin_code_id", "")),
    }


def redact_secrets(value, extra_secrets=()):
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if v else "") if (k in SESSION_KEYS or str(k).lower() in ("cookie", "set-cookie", "password")) else redact_secrets(v, extra_secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item, extra_secrets) for item in value]
    if isinstance(value, str):
        text = value
        for sec in extra_secrets:
            if sec and len(sec) >= 4:
                text = text.replace(sec, "[REDACTED]")
        for pat, rep in _SECRET_PATTERNS:
            text = pat.sub(rep, text)
        return text
    return value


def atomic_write_json(path, payload, mode=0o600, owner=None):
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".gdjt-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        if owner is not None and hasattr(os, "chown") and os.geteuid() == 0:
            os.chown(tmp, owner[0], owner[1])
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_session(path):
    p = Path(path)
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    sess = data.get("session") if isinstance(data.get("session"), dict) else {}
    return {
        "session": {
            "pg_asp_session_id": str(sess.get("pg_asp_session_id") or "").strip(),
            "pg_asp_weixin_code_id": str(sess.get("pg_asp_weixin_code_id") or "").strip(),
        },
        "updated_at": data.get("updated_at"),
        "verified_at": data.get("verified_at"),
        "student_id": data.get("student_id", ""),
        "student_name": data.get("student_name", ""),
        "source": data.get("source", ""),
    }


def save_session(path, session, expected=None, lock_path=None, metadata=None, owner=None):
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = Path(lock_path) if lock_path else target.with_name(".session.lock")
    with locked_file(lock):
        cfg = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
        current = cfg.get("session") if isinstance(cfg.get("session"), dict) else {}
        if expected is not None and any(str(current.get(k, "")) != str(v) for k, v in expected.items()):
            return False
        updated = dict(current)
        for k in SESSION_KEYS:
            if k in session:
                updated[k] = session[k]
        cfg["session"] = updated
        if metadata:
            for k, v in metadata.items():
                if k != "session":
                    cfg[k] = v
        atomic_write_json(target, cfg, mode=0o600, owner=owner)
        return True


def validate_session(session, expected_student_id="", base_url=BASE_URL, timeout=15):
    sid = (session or {}).get("pg_asp_session_id", "").strip()
    if not sid:
        raise SessionExpired("缺少会话凭证")
    client = GdjtClient(sid, (session or {}).get("pg_asp_weixin_code_id", ""), timeout=timeout, base_url=base_url)
    info = client.get_student_info()
    if info.get("state") != "success":
        raise SessionExpired("讲堂学生身份接口未通过认证")
    data = info.get("data") or {}
    student_id = str(data.get("StudentId", "")).strip()
    expected = (expected_student_id or "").strip()
    if expected and student_id != expected:
        raise IdentityMismatchError(f"账号身份不匹配：期望 {expected}，实际 {student_id or '未知'}")
    if client.get_lecture_num().get("state") != "success":
        raise SessionExpired("讲堂统计接口未通过认证")
    if client.get_lecture_list(page=1, page_size=1).get("state") != "success":
        raise SessionExpired("讲堂列表接口未通过认证")
    return {
        "session": {"pg_asp_session_id": client.session_id, "pg_asp_weixin_code_id": client.weixin_code_id},
        "student_id": student_id,
        "student_name": str(data.get("StudentName") or data.get("Name") or "").strip(),
        "server_offset": client.server_offset,
        "verified_at": time.time(),
    }


def import_session(session_path, raw_payload, expected_student_id="", base_url=BASE_URL, lock_path=None, backup_path=None, owner=None, source="import", timeout=15):
    try:
        cand = parse_candidate(raw_payload)
    except (ValueError, TypeError) as exc:
        raise SessionImportError(f"授权文件格式无效: {exc}", code="invalid_payload") from exc
    try:
        verified = validate_session(cand, expected_student_id=expected_student_id, base_url=base_url, timeout=timeout)
    except IdentityMismatchError as exc:
        raise SessionImportError(str(exc), code="identity_mismatch") from exc
    except SessionExpired as exc:
        raise SessionImportError(f"新授权已失效或未登录: {exc}", code="session_expired") from exc
    except OSError as exc:
        raise SessionImportError(f"无法连接学校服务器验证会话: {type(exc).__name__}", code="network_error") from exc

    target = Path(session_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = Path(lock_path) if lock_path else target.with_name(".session.lock")
    with locked_file(lock):
        if target.exists() and backup_path:
            bak = Path(backup_path).resolve()
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak_tmp = bak.with_suffix(".tmp")
            bak_tmp.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(bak_tmp, 0o600)
            if owner is not None and hasattr(os, "chown") and os.geteuid() == 0:
                os.chown(bak_tmp, owner[0], owner[1])
            os.replace(bak_tmp, bak)

        obj = {}
        if target.exists():
            try:
                obj = json.loads(target.read_text(encoding="utf-8"))
            except ValueError:
                obj = {}
        if not isinstance(obj, dict):
            obj = {}
        obj.update({
            "session": verified["session"],
            "updated_at": verified["verified_at"],
            "verified_at": verified["verified_at"],
            "student_id": verified["student_id"],
            "student_name": verified["student_name"],
            "source": source,
        })
        atomic_write_json(target, obj, mode=0o600, owner=owner)

    return {
        "ok": True,
        "student_id": verified["student_id"],
        "student_name": verified["student_name"],
        "verified_at": verified["verified_at"],
        "source": source,
    }
