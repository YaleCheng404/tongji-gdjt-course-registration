"""Tongji GDJT HTTPS API client and server clock synchronization (Python 3.9+ stdlib)."""
import gzip
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie

BASE_URL = "https://lecture.tongji.edu.cn"
CST = timezone(timedelta(hours=8))
CLIENT_AUTH = "Basic cTN4YXRwbTV0eHc0MmtoejVjYzg1YWY0OmI1dTRteWVrZDVkYno0cGUxcTFoY3dnb3h4eXR0bTM3"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 MicroMessenger/7.0.20"
)
_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$")


def parse_iso_timestamp(value, default_tz=CST):
    """Parse ISO-8601 timestamps including 7-digit fractional seconds on Python 3.9+."""
    text = str(value or "").strip()
    m = _ISO_RE.match(text)
    if not m:
        raise ValueError(f"invalid ISO timestamp: {text!r}")
    date_s, time_s, frac_s, tz_s = m.groups()
    iso = f"{date_s}T{time_s}"
    if frac_s:
        iso += "." + frac_s[:6].ljust(6, "0")
    if tz_s:
        iso += "+00:00" if tz_s == "Z" else (f"{tz_s[:3]}:{tz_s[3:]}" if len(tz_s) == 5 and ":" not in tz_s else tz_s)
    dt = datetime.fromisoformat(iso)
    return (dt if dt.tzinfo is not None or default_tz is None else dt.replace(tzinfo=default_tz)).timestamp()


def probe_connectivity(base_url=BASE_URL, timeout=8):
    """Check DNS and TCP/HTTP(S) reachability without sending cookies."""
    url = (base_url or BASE_URL).rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    port = parsed.port or (443 if (parsed.scheme or "https").lower() == "https" else 80)
    if not host:
        return {"reachable": False, "dns_ok": False, "tcp_ok": False, "error": "invalid_base_url"}
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return {"reachable": False, "dns_ok": False, "tcp_ok": False, "host": host, "error": type(exc).__name__}

    req = urllib.request.Request(url + "/", method="HEAD", headers={"User-Agent": DEFAULT_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"reachable": True, "dns_ok": True, "tcp_ok": True, "host": host, "http_status": resp.status}
    except urllib.error.HTTPError as exc:
        return {"reachable": True, "dns_ok": True, "tcp_ok": True, "host": host, "http_status": exc.code}
    except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
        return {"reachable": False, "dns_ok": True, "tcp_ok": False, "host": host, "error": type(exc).__name__}


class SessionExpired(Exception):
    """Session cookie expired or unauthenticated."""


class GdjtClient:
    def __init__(self, session_id: str, weixin_code_id: str = "", ua: str = DEFAULT_UA, timeout: int = 15, base_url: str = BASE_URL):
        self.session_id = (session_id or "").strip()
        self.weixin_code_id = (weixin_code_id or "").strip()
        self.ua = ua
        self.timeout = timeout
        self.base_url = (base_url or BASE_URL).rstrip("/")
        self._allowed_host = (urllib.parse.urlsplit(self.base_url).hostname or "lecture.tongji.edu.cn").lower()
        self.server_offset = 0.0
        self.cookie_update_callback = None

    def _accept_response_cookies(self, headers):
        old = {"pg_asp_session_id": self.session_id, "pg_asp_weixin_code_id": self.weixin_code_id}
        new = dict(old)
        names = {"PG.ASP.Session.ID": "pg_asp_session_id", "PG.ASP.WeiXinCode.ID": "pg_asp_weixin_code_id"}
        for header in headers.get_all("Set-Cookie", []):
            c = SimpleCookie()
            c.load(header)
            for name, key in names.items():
                if name in c:
                    item = c[name]
                    domain = (item["domain"] or "").lstrip(".").lower()
                    if (not domain or domain == self._allowed_host) and item.value and item["max-age"] != "0":
                        new[key] = item.value
        if new != old:
            if self.cookie_update_callback:
                self.cookie_update_callback(old, new)
            self.session_id = new["pg_asp_session_id"]
            self.weixin_code_id = new["pg_asp_weixin_code_id"]

    def _cookie_header(self) -> str:
        c = f"PG.ASP.Session.ID={self.session_id}"
        return f"{c}; PG.ASP.WeiXinCode.ID={self.weixin_code_id}" if self.weixin_code_id else c

    def _request(self, method: str, path: str, params: dict = None, form: dict = None) -> dict:
        url = self.base_url + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        data, content_type = (None, None)
        if form is not None:
            boundary = "----pybotboundary"
            body = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in form.items())
            data = (body + f"--{boundary}--\r\n").encode("utf-8")
            content_type = f"multipart/form-data; boundary={boundary}"

        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Cookie": self._cookie_header(),
                "Authorization": CLIENT_AUTH,
                "User-Agent": self.ua,
                "Accept": "application/json, text/plain, */*",
                "Accept-Encoding": "gzip",
                "Origin": self.base_url,
                "Referer": self.base_url + "/",
            },
        )
        if content_type:
            req.add_header("Content-Type", content_type)

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = gzip.decompress(r.read()) if r.headers.get("Content-Encoding") == "gzip" else r.read()
                d = json.loads(raw.decode("utf-8", "replace"))
                if isinstance(d, dict) and d.get("state") != "success":
                    msg = str(d.get("msg", ""))
                    if any(x in msg for x in ("未登录", "登录超时", "登录失效", "登录过期")):
                        raise SessionExpired("服务端返回未登录或登录超时")
                self._accept_response_cookies(r.headers)
                return d
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SessionExpired(f"HTTP {e.code}") from e
            raise

    def _sync_clock(self, server_time_str: str):
        try:
            self.server_offset = parse_iso_timestamp(server_time_str) - time.time()
        except Exception:
            pass

    def server_now(self) -> float:
        return time.time() + self.server_offset

    def get_lecture_list(self, page=1, page_size=10, status=0, time_=0, class_level=0) -> dict:
        d = self._request(
            "GET",
            "/api/gj/studentwx/lecturehallapi/GetLectureHallList",
            params={"page": page, "pageSize": page_size, "status": status, "time": time_, "classLevel": class_level},
        )
        if isinstance(d.get("data"), dict) and d["data"].get("nowtime"):
            self._sync_clock(d["data"]["nowtime"])
        return d

    def get_lecture_detail(self, data_id: str) -> dict:
        return self._request("GET", "/api/gj/studentwx/lecturehallapi/GetLectureHall", params={"DataId": data_id})

    def set_credentials(self, data_id: str) -> dict:
        d = self._request("POST", "/api/gj/studentwx/studentapi/SetCredentials", form={"dataId": data_id})
        if (d.get("data") or {}).get("time"):
            self._sync_clock(d["data"]["time"])
        return d

    def signup(self, code: str) -> dict:
        return self._request("POST", "/api/gj/studentwx/studentapi/SginInLectureHallCredentials", form={"code": code})

    def get_signin_time(self, data_id: str) -> dict:
        d = self._request("POST", "/api/gj/studentwx/studentapi/GetSginInTime", form={"dataId": data_id})
        if (d.get("data") or {}).get("time"):
            self._sync_clock(d["data"]["time"])
        return d

    def get_lecture_num(self) -> dict:
        return self._request("GET", "/api/gj/studentwx/studentapi/GetLectureHallNum")

    def get_student_info(self) -> dict:
        return self._request("GET", "/api/gj/studentwx/studentapi/StudentInfo")
