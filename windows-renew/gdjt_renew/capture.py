"""Windows WinINET PAC management, h11-based scoped HTTPS capture, and safe candidate IO."""
import ctypes
import datetime
import gzip
import ipaddress
import json
import os
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer

import h11
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

try:
    import winreg
except ImportError:
    winreg = None

TARGET_HOST = "lecture.tongji.edu.cn"
COOKIE_NAMES = {"PG.ASP.Session.ID": "pg_asp_session_id", "PG.ASP.WeiXinCode.ID": "pg_asp_weixin_code_id"}
INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _clean_val(name, value, required=False):
    val = "" if value is None else value
    if not isinstance(val, str):
        raise ValueError(f"{name} 必须为字符串")
    val = val.strip()
    if required and not val:
        raise ValueError(f"缺少必需字段 {name}")
    if any(ch in val for ch in ("\r", "\n", "\x00", ";")) or len(val) > 1024:
        raise ValueError(f"{name} 内容无效")
    return val


def parse_candidate_file(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("授权文件格式必须为 JSON 对象")
    sess = data.get("session") if isinstance(data.get("session"), dict) else data
    if not isinstance(sess, dict):
        raise ValueError("授权文件缺少 session 对象")
    return {
        "session": {
            "pg_asp_session_id": _clean_val("pg_asp_session_id", sess.get("pg_asp_session_id"), required=True),
            "pg_asp_weixin_code_id": _clean_val("pg_asp_weixin_code_id", sess.get("pg_asp_weixin_code_id", "")),
        },
        "captured_at": data.get("captured_at"),
        "source": data.get("source", "candidate_file"),
    }


def write_candidate_temp(directory, session_dict, captured_at, source="windows_capture"):
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "session": {
            "pg_asp_session_id": session_dict["pg_asp_session_id"],
            "pg_asp_weixin_code_id": session_dict.get("pg_asp_weixin_code_id", ""),
        },
        "captured_at": captured_at,
        "source": source,
    }
    fd, tmp_path = tempfile.mkstemp(prefix="login-candidate-", suffix=".json", dir=target_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    return Path(tmp_path)


def secure_delete(path):
    if not path:
        return False
    file_path = Path(path)
    if not file_path.exists():
        return False
    try:
        size = file_path.stat().st_size
        if size > 0:
            with file_path.open("r+b") as handle:
                handle.write(b"\x00" * size)
                handle.flush()
                os.fsync(handle.fileno())
    except OSError:
        pass
    try:
        file_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def build_pac_script(capture_port, existing_proxy_enable=0, existing_proxy_server=""):
    fallback = "DIRECT"
    if existing_proxy_enable and existing_proxy_server:
        server = str(existing_proxy_server).strip()
        if "=" not in server and ";" not in server and server:
            fallback = f"PROXY {server}"
        else:
            for prefix in ("https=", "http="):
                for part in server.split(";"):
                    if part.strip().lower().startswith(prefix):
                        fallback = "PROXY " + part.split("=", 1)[1].strip()
                        break
                if fallback != "DIRECT":
                    break
    return (
        "function FindProxyForURL(url, host) {\n"
        f'  if (host.toLowerCase() === "{TARGET_HOST}") return "PROXY 127.0.0.1:{int(capture_port)}";\n'
        f"  return {json.dumps(fallback)};\n"
        "}\n"
    )


def _read_wininet_proxy():
    if winreg is None:
        return {"ProxyEnable": 0, "ProxyServer": "", "AutoConfigURL": None}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INTERNET_SETTINGS_KEY, 0, winreg.KEY_READ) as key:
        def _q(name, default=None):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return default
        return {"ProxyEnable": int(_q("ProxyEnable", 0) or 0), "ProxyServer": str(_q("ProxyServer", "") or ""), "AutoConfigURL": _q("AutoConfigURL", None)}


def _write_wininet_autoconfig(pac_url):
    if winreg is None:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INTERNET_SETTINGS_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if pac_url:
            winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, str(pac_url))
        else:
            try:
                winreg.DeleteValue(key, "AutoConfigURL")
            except FileNotFoundError:
                pass
    if sys.platform == "win32":
        try:
            ctypes.windll.wininet.InternetSetOptionW(0, 39, 0, 0)
            ctypes.windll.wininet.InternetSetOptionW(0, 37, 0, 0)
        except Exception:
            pass


class WindowsPacManager:
    def __init__(self, backup_path):
        self.backup_path = Path(backup_path)
        self.active = False

    def apply_pac(self, pac_url):
        if not self.backup_path.exists():
            self.backup_path.parent.mkdir(parents=True, exist_ok=True)
            self.backup_path.write_text(json.dumps(_read_wininet_proxy(), ensure_ascii=False, indent=2), encoding="utf-8")
        _write_wininet_autoconfig(pac_url)
        self.active = True

    def restore(self):
        if self.backup_path.exists():
            try:
                state = json.loads(self.backup_path.read_text(encoding="utf-8"))
                _write_wininet_autoconfig(state.get("AutoConfigURL"))
            finally:
                self.backup_path.unlink(missing_ok=True)
        elif self.active:
            _write_wininet_autoconfig(None)
        self.active = False


def ensure_local_ca(ca_dir):
    directory = Path(ca_dir)
    directory.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = directory / "gdjt-local-ca.crt", directory / "gdjt-local-ca.key"
    if cert_path.exists() and key_path.exists():
        return x509.load_pem_x509_certificate(cert_path.read_bytes()), serialization.load_pem_private_key(key_path.read_bytes(), password=None), cert_path, key_path

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"), x509.NameAttribute(NameOID.ORGANIZATION_NAME, "GDJT Renew"), x509.NameAttribute(NameOID.COMMON_NAME, "GDJT Renew Local CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=False, key_cert_sign=True, crl_sign=True, content_commitment=False, data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, cert_path, key_path


def sign_leaf_cert(ca_cert, ca_key, hostname):
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        san = [x509.IPAddress(ipaddress.ip_address(hostname))]
    except ValueError:
        san = [x509.DNSName(hostname)]
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
        .issuer_name(ca_cert.subject).public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=90))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM), leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _certutil(args, timeout=15):
    return subprocess.run(["certutil", "-user"] + args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def is_ca_installed_windows(ca_cert_path):
    thumb = x509.load_pem_x509_certificate(Path(ca_cert_path).read_bytes()).fingerprint(hashes.SHA1()).hex().lower()
    return thumb in _certutil(["-store", "Root"]).stdout.replace(" ", "").lower()


def install_ca_windows(ca_cert_path):
    proc = _certutil(["-addstore", "-f", "Root", str(ca_cert_path)], timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "安装根证书失败")


def uninstall_ca_windows(ca_cert_path):
    thumb = x509.load_pem_x509_certificate(Path(ca_cert_path).read_bytes()).fingerprint(hashes.SHA1()).hex()
    return _certutil(["-delstore", "Root", thumb], timeout=20).returncode == 0


def parse_cookie_header(value):
    found = {}
    for part in str(value or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip().strip('"')
        if k in COOKIE_NAMES and v:
            found[COOKIE_NAMES[k]] = v
    return found


def parse_set_cookie_header(value):
    segs = [s.strip() for s in str(value or "").split(";") if s.strip()]
    if not segs or "=" not in segs[0]:
        return {}
    k, v = segs[0].split("=", 1)
    k, v = k.strip(), v.strip().strip('"')
    if k not in COOKIE_NAMES or not v or any(a.lower().replace(" ", "") == "max-age=0" for a in segs[1:]):
        return {}
    return {COOKIE_NAMES[k]: v}


def rewrite_request_headers(headers):
    out = []
    has_ae = False
    for k, v in headers:
        if k.lower() == b"accept-encoding":
            if not has_ae:
                out.append((b"accept-encoding", b"gzip"))
                has_ae = True
        else:
            out.append((k, v))
    return out


def _decompress_body(body, ce):
    ce = (ce or "").strip().lower()
    if not ce or ce == "identity":
        return body
    if ce == "gzip":
        return gzip.decompress(body)
    if ce == "deflate":
        try:
            return zlib.decompress(body)
        except zlib.error:
            return zlib.decompress(body, -zlib.MAX_WBITS)
    raise ValueError(f"unsupported:{ce}")


def _read_h11_message(sock, conn):
    head_event = None
    body_chunks = []
    while True:
        event = conn.next_event()
        if event is h11.NEED_DATA:
            chunk = sock.recv(16384)
            conn.receive_data(chunk)
            if not chunk and head_event is None:
                return None
            continue
        if isinstance(event, (h11.Request, h11.Response)):
            head_event = event
        elif isinstance(event, h11.Data):
            body_chunks.append(event.data)
        elif isinstance(event, h11.EndOfMessage):
            return head_event, b"".join(body_chunks)
        elif isinstance(event, h11.ConnectionClosed):
            return (head_event, b"".join(body_chunks)) if head_event is not None else None


def _send_h11_message(sock, conn, event, body):
    sock.sendall(conn.send(event))
    if body:
        sock.sendall(conn.send(h11.Data(data=body)))
    sock.sendall(conn.send(h11.EndOfMessage()))


def _tunnel_passthrough(client_sock, upstream_sock):
    sockets = [client_sock, upstream_sock]
    while True:
        readable, _, exc = select.select(sockets, [], sockets, 30)
        if exc or not readable:
            break
        for s in readable:
            other = upstream_sock if s is client_sock else client_sock
            data = s.recv(16384)
            if not data:
                return
            other.sendall(data)


class ScopedCaptureSession:
    """Runs local PAC + h11-powered scoped HTTPS proxy for lecture.tongji.edu.cn only."""

    def __init__(self, ca_dir, temp_dir, target_host=TARGET_HOST, upstream_host=None, upstream_port=None, upstream_cafile=None, on_event=None, capture_port=0, manage_system_proxy=True, proxy_backup_path=None):
        self.ca_dir, self.temp_dir = Path(ca_dir), Path(temp_dir)
        self.target_host = target_host.lower()
        self.upstream_host, self.upstream_port, self.upstream_cafile = upstream_host, upstream_port, upstream_cafile
        self.on_event, self.requested_port, self.manage_system_proxy = on_event, int(capture_port), manage_system_proxy
        self.proxy_backup_path = Path(proxy_backup_path) if proxy_backup_path else (self.temp_dir / "proxy_backup.json")

        self.ca_cert, self.ca_key, self.ca_cert_path, _ = ensure_local_ca(self.ca_dir)
        self.leaf_cert_pem, self.leaf_key_pem = sign_leaf_cert(self.ca_cert, self.ca_key, self.target_host)
        self.proxy_server = self.pac_server = self.pac_manager = self.candidate_path = self.candidate_data = None
        self.done_event = threading.Event()
        self.diagnostics = {"pac_fetched": 0, "connect_target_seen": 0, "connect_passthrough_seen": 0, "tls_accepted": 0, "tls_errors": [], "studentwx_seen": 0, "captured": False}
        self._lock = threading.Lock()
        self._observed_cookies = {}
        self._leaf_files = None

    def _emit(self, name, detail=""):
        if self.on_event:
            try:
                self.on_event(name, detail)
            except Exception:
                pass

    def _server_ssl_context(self):
        fd_c, cert_file = tempfile.mkstemp(prefix="gdjt-leaf-", suffix=".crt", dir=self.temp_dir)
        fd_k, key_file = tempfile.mkstemp(prefix="gdjt-leaf-", suffix=".key", dir=self.temp_dir)
        os.close(fd_c)
        os.close(fd_k)
        Path(cert_file).write_bytes(self.leaf_cert_pem)
        Path(key_file).write_bytes(self.leaf_key_pem)
        self._leaf_files = (Path(cert_file), Path(key_file))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
        return ctx

    def start(self):
        server_ssl_ctx = self._server_ssl_context()
        owner = self

        class ProxyHandler(StreamRequestHandler):
            def handle(self):
                first = self.rfile.readline(8192).decode("latin1").strip()
                parts = first.split()
                if len(parts) < 2 or parts[0].upper() != "CONNECT":
                    if first:
                        self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                    return
                while True:
                    hdr = self.rfile.readline(8192)
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break

                host, port = (parts[1].rsplit(":", 1)[0], int(parts[1].rsplit(":", 1)[1])) if ":" in parts[1] else (parts[1], 443)
                if host.lower() != owner.target_host:
                    with owner._lock:
                        owner.diagnostics["connect_passthrough_seen"] += 1
                    try:
                        up = socket.create_connection((host, port), timeout=10)
                    except OSError:
                        self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                        return
                    self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    self.wfile.flush()
                    try:
                        _tunnel_passthrough(self.connection, up)
                    finally:
                        up.close()
                    return

                with owner._lock:
                    owner.diagnostics["connect_target_seen"] += 1
                owner._emit("connect_seen", host)
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                try:
                    tls_client = server_ssl_ctx.wrap_socket(self.connection, server_side=True)
                except Exception as exc:
                    with owner._lock:
                        owner.diagnostics["tls_errors"].append(type(exc).__name__)
                    owner._emit("tls_error", type(exc).__name__)
                    return

                with owner._lock:
                    owner.diagnostics["tls_accepted"] += 1
                owner._emit("tls_accepted", host)

                up_tls = None
                try:
                    raw_up = socket.create_connection((owner.upstream_host or host, int(owner.upstream_port or port)), timeout=15)
                    up_tls = ssl.create_default_context(cafile=owner.upstream_cafile).wrap_socket(raw_up, server_hostname=host)
                    srv_conn, cli_conn = h11.Connection(h11.SERVER), h11.Connection(h11.CLIENT)

                    while True:
                        req_pair = _read_h11_message(tls_client, srv_conn)
                        if req_pair is None:
                            break
                        req_ev, req_body = req_pair
                        up_req = h11.Request(method=req_ev.method, target=req_ev.target, headers=rewrite_request_headers(req_ev.headers), http_version=req_ev.http_version)
                        _send_h11_message(up_tls, cli_conn, up_req, req_body)

                        resp_pair = _read_h11_message(up_tls, cli_conn)
                        if resp_pair is None:
                            break
                        resp_ev, resp_body = resp_pair

                        has_body = req_ev.method.upper() != b"HEAD" and resp_ev.status_code not in (204, 304) and not (100 <= resp_ev.status_code < 200)
                        fwd_headers = [(k, v) for k, v in resp_ev.headers if k.lower() not in (b"transfer-encoding", b"content-length")]
                        if has_body:
                            fwd_headers.append((b"content-length", str(len(resp_body)).encode("ascii")))
                        _send_h11_message(tls_client, srv_conn, h11.Response(status_code=resp_ev.status_code, headers=fwd_headers, reason=resp_ev.reason, http_version=resp_ev.http_version), resp_body if has_body else b"")

                        ex_cookies = {}
                        for k, v in req_ev.headers:
                            if k.lower() == b"cookie":
                                ex_cookies.update(parse_cookie_header(v.decode("latin1", "replace")))
                        ce = ""
                        for k, v in resp_ev.headers:
                            kl = k.lower()
                            if kl == b"set-cookie":
                                ex_cookies.update(parse_set_cookie_header(v.decode("latin1", "replace")))
                            elif kl == b"content-encoding":
                                ce = v.decode("latin1", "replace").strip().lower()
                        with owner._lock:
                            if ex_cookies:
                                owner._observed_cookies.update(ex_cookies)
                            snap_cookies = dict(owner._observed_cookies)

                        req_path = req_ev.target.decode("latin1", "replace").split("?", 1)[0]
                        if "/studentwx/" in req_path:
                            with owner._lock:
                                owner.diagnostics["studentwx_seen"] += 1
                            owner._emit("studentwx_seen", req_path)
                            if resp_ev.status_code == 200:
                                try:
                                    parsed = json.loads(_decompress_body(resp_body, ce).decode("utf-8", "replace"))
                                    if isinstance(parsed, dict) and parsed.get("state") == "success" and snap_cookies.get("pg_asp_session_id"):
                                        snap_cookies.setdefault("pg_asp_weixin_code_id", "")
                                        if not owner.done_event.is_set():
                                            with owner._lock:
                                                if not owner.done_event.is_set():
                                                    ts = time.time()
                                                    owner.candidate_path = write_candidate_temp(owner.temp_dir, snap_cookies, ts)
                                                    owner.candidate_data = {"session": snap_cookies, "captured_at": ts, "source": "windows_capture"}
                                                    owner.diagnostics["captured"] = True
                                                    owner.done_event.set()
                                            owner._emit("candidate_captured", "已捕获讲堂会话")
                                except Exception as exc:
                                    owner._emit("studentwx_skipped", f"{req_path} ({type(exc).__name__})")

                        if srv_conn.our_state is h11.DONE and srv_conn.their_state is h11.DONE and cli_conn.our_state is h11.DONE and cli_conn.their_state is h11.DONE:
                            srv_conn.start_next_cycle()
                            cli_conn.start_next_cycle()
                        else:
                            break
                except (EOFError, OSError, ssl.SSLError, h11.ProtocolError):
                    pass
                finally:
                    for s in (up_tls, tls_client):
                        if s is not None:
                            try:
                                s.close()
                            except OSError:
                                pass

        ThreadingTCPServer.allow_reuse_address = True
        self.proxy_server = ThreadingTCPServer(("127.0.0.1", self.requested_port), ProxyHandler)
        self.proxy_server.daemon_threads = True
        threading.Thread(target=self.proxy_server.serve_forever, daemon=True).start()
        proxy_port = self.proxy_server.server_address[1]

        existing = _read_wininet_proxy() if self.manage_system_proxy else {"ProxyEnable": 0, "ProxyServer": ""}
        pac_body = build_pac_script(proxy_port, existing.get("ProxyEnable", 0), existing.get("ProxyServer", "")).encode("utf-8")

        class PacHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/gdjt.pac":
                    self.send_error(404)
                    return
                with owner._lock:
                    owner.diagnostics["pac_fetched"] += 1
                owner._emit("pac_fetched", "/gdjt.pac")
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ns-proxy-autoconfig")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(pac_body)))
                self.end_headers()
                self.wfile.write(pac_body)

            def log_message(self, *args):
                pass

        ThreadingHTTPServer.allow_reuse_address = True
        self.pac_server = ThreadingHTTPServer(("127.0.0.1", 0), PacHandler)
        self.pac_server.daemon_threads = True
        threading.Thread(target=self.pac_server.serve_forever, daemon=True).start()
        pac_url = f"http://127.0.0.1:{self.pac_server.server_address[1]}/gdjt.pac"

        if self.manage_system_proxy:
            self.pac_manager = WindowsPacManager(self.proxy_backup_path)
            self.pac_manager.apply_pac(pac_url)
        return {"proxy_port": proxy_port, "pac_url": pac_url}

    def wait(self, timeout=600):
        return self.done_event.wait(timeout=timeout)

    def stop(self):
        if self.pac_manager is not None:
            try:
                self.pac_manager.restore()
            except Exception:
                pass
            self.pac_manager = None
        for srv in (self.pac_server, self.proxy_server):
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
        self.pac_server = self.proxy_server = None
        if self._leaf_files:
            for p in self._leaf_files:
                p.unlink(missing_ok=True)
            self._leaf_files = None
