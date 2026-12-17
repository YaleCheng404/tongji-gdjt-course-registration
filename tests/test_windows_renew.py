import gzip
import json
import socket
import ssl
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from gdjt_renew.ssh import ConfigStore, HostKeyVerificationError, push_session_candidate

try:
    from gdjt_renew.capture import (
        ScopedCaptureSession,
        build_pac_script,
        ensure_local_ca,
        parse_candidate_file,
        parse_cookie_header,
        parse_set_cookie_header,
        rewrite_request_headers,
        secure_delete,
        sign_leaf_cert,
        write_candidate_temp,
    )

    HAS_CAPTURE_DEPS = True
except ImportError:
    HAS_CAPTURE_DEPS = False


class SshAndConfigTests(unittest.TestCase):
    def test_config_store_and_ssh_security(self):
        with tempfile.TemporaryDirectory() as t:
            store = ConfigStore(t)
            store.save({"host": "192.168.8.1", "password": "secret-should-not-save"})
            self.assertNotIn("secret-should-not-save", store.settings_path.read_text(encoding="utf-8"))

            known = Path(t) / "known_hosts"
            with self.assertRaises(HostKeyVerificationError):
                push_session_candidate("192.168.8.1", 22, "root", known, {"session": {"pg_asp_session_id": "ABC"}})

            seen = {}

            def fake_run(cmd, input=None, **kw):
                seen["cmd"], seen["input"] = cmd, input

                class R:
                    returncode, stdout, stderr = 0, '{"ok": true, "student_id": "2512345"}', ""

                return R()

            with patch("gdjt_renew.ssh.known_hosts_has_host", return_value=True), patch(
                "gdjt_renew.ssh.find_openssh_binary", return_value="ssh.exe"
            ), patch("gdjt_renew.ssh.subprocess.run", side_effect=fake_run):
                rc, res = push_session_candidate("192.168.8.1", 22, "root", known, {"session": {"pg_asp_session_id": "SECRET_SID"}})
            self.assertEqual(rc, 0)
            self.assertTrue(res["ok"])
            self.assertNotIn("SECRET_SID", " ".join(seen["cmd"]))
            self.assertIn("SECRET_SID", seen["input"])


@unittest.skipUnless(HAS_CAPTURE_DEPS, "cryptography and h11 packages required")
class CaptureAndH11Tests(unittest.TestCase):
    def test_candidate_io_pac_and_cookie_parsers(self):
        with tempfile.TemporaryDirectory() as t:
            p = write_candidate_temp(t, {"pg_asp_session_id": "SID_999", "pg_asp_weixin_code_id": "WX_999"}, 123.0)
            self.assertEqual(parse_candidate_file(p)["session"]["pg_asp_session_id"], "SID_999")
            self.assertTrue(secure_delete(p))
            self.assertFalse(p.exists())

        self.assertIn("PROXY 127.0.0.1:10808", build_pac_script(18080, 1, "127.0.0.1:10808"))
        self.assertIn('"DIRECT"', build_pac_script(18080, 0, ""))

        rewritten = rewrite_request_headers([(b"host", b"lecture.tongji.edu.cn"), (b"Accept-Encoding", b"gzip, deflate, br")])
        self.assertEqual(dict(rewritten)[b"accept-encoding"], b"gzip")

        parsed = parse_cookie_header('bad=a/b:c; PG.ASP.Session.ID="SID+1=="; PG.ASP.WeiXinCode.ID=WX1')
        self.assertEqual(parsed, {"pg_asp_session_id": "SID+1==", "pg_asp_weixin_code_id": "WX1"})
        self.assertEqual(parse_set_cookie_header("PG.ASP.Session.ID=DEAD; Max-Age=0"), {})

    def test_h11_scoped_capture_gzip_oauth_and_passthrough(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            ca_dir, temp_dir = tmp / "ca", tmp / "tmp"
            temp_dir.mkdir(parents=True)
            ca_cert, ca_key, ca_cert_path, _ = ensure_local_ca(ca_dir)
            up_cert_pem, up_key_pem = sign_leaf_cert(ca_cert, ca_key, "lecture.tongji.edu.cn")
            cert_f, key_f = tmp / "up.crt", tmp / "up.key"
            cert_f.write_bytes(up_cert_pem)
            key_f.write_bytes(up_key_pem)

            seen_ae = []

            class SchoolHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def do_GET(self):
                    seen_ae.append(self.headers.get("Accept-Encoding", ""))
                    if self.path == "/api/gj/weixinapi/Callback":
                        self.send_response(200)
                        self.send_header("Set-Cookie", "PG.ASP.Session.ID=OAUTH_SID; Path=/; HttpOnly")
                        self.send_header("Set-Cookie", "PG.ASP.WeiXinCode.ID=OAUTH_WX; Path=/")
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"{}")
                        return
                    gz = gzip.compress(json.dumps({"state": "success", "data": {"num": 1}}).encode())
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(f"{len(gz):x}\r\n".encode() + gz + b"\r\n0\r\n\r\n")

                def log_message(self, *args):
                    pass

            srv = ThreadingHTTPServer(("127.0.0.1", 0), SchoolHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(cert_f), keyfile=str(key_f))
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            class PlainHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"OK")

                def log_message(self, *args):
                    pass

            other = ThreadingHTTPServer(("127.0.0.1", 0), PlainHandler)
            threading.Thread(target=other.serve_forever, daemon=True).start()
            self.addCleanup(other.server_close)
            self.addCleanup(other.shutdown)

            cap = ScopedCaptureSession(ca_dir, temp_dir, upstream_host="127.0.0.1", upstream_port=srv.server_address[1], upstream_cafile=str(ca_cert_path), manage_system_proxy=False)
            info = cap.start()
            self.addCleanup(cap.stop)

            self.assertIn(str(info["proxy_port"]), urllib.request.urlopen(info["pac_url"], timeout=5).read().decode())

            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"https": f"http://127.0.0.1:{info['proxy_port']}"}),
                urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(ca_cert_path))),
            )
            opener.open(urllib.request.Request("https://lecture.tongji.edu.cn/api/gj/weixinapi/Callback", headers={"Accept-Encoding": "gzip, deflate, br"}), timeout=5).read()
            resp = opener.open(urllib.request.Request("https://lecture.tongji.edu.cn/api/gj/studentwx/studentapi/GetLectureHallNum", headers={"Accept-Encoding": "gzip, deflate, br"}), timeout=5)
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(gzip.decompress(resp.read())), {"state": "success", "data": {"num": 1}})
            self.assertTrue(cap.wait(timeout=5))
            self.assertTrue(all(x == "gzip" for x in seen_ae), seen_ae)
            self.assertEqual(cap.candidate_data["session"], {"pg_asp_session_id": "OAUTH_SID", "pg_asp_weixin_code_id": "OAUTH_WX"})

            # Passthrough check
            s = socket.create_connection(("127.0.0.1", info["proxy_port"]), timeout=5)
            s.sendall(f"CONNECT 127.0.0.1:{other.server_address[1]} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            self.assertIn(b"200 Connection Established", s.recv(1024))
            s.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            self.assertIn(b"OK", s.recv(1024))
            s.close()
