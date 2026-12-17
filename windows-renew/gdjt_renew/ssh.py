"""Non-secret configuration store and Windows built-in OpenSSH router transport."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

WIN_OPENSSH_DIR = Path(r"C:\Windows\System32\OpenSSH")


class SshError(RuntimeError):
    pass


class HostKeyVerificationError(SshError):
    pass


class ConfigStore:
    def __init__(self, base_dir=None):
        local_app = base_dir or os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        self.base_dir = Path(local_app) if base_dir else (Path(local_app) / "GDJT-Renew")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.base_dir / "settings.json"
        self.known_hosts_path = self.base_dir / "known_hosts"
        self.proxy_backup_path = self.base_dir / "proxy_backup.json"
        self.ca_dir = self.base_dir / "ca"
        self.temp_dir = self.base_dir / "tmp"
        self.ca_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    def _defaults(self):
        return {
            "host": "192.168.8.1",
            "port": 22,
            "username": "root",
            "auth_mode": "key",
            "key_path": str(Path.home() / ".ssh" / "id_ed25519"),
            "capture_port": 18080,
        }

    def load(self):
        cfg = self._defaults()
        if self.settings_path.exists():
            try:
                loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update({k: loaded[k] for k in cfg if k in loaded and loaded[k] is not None})
            except (OSError, ValueError):
                pass
        return cfg

    def save(self, settings):
        cfg = self._defaults()
        cfg.update({k: settings[k] for k in cfg if k in settings and settings[k] is not None})
        cfg["port"] = int(cfg["port"])
        cfg["capture_port"] = int(cfg["capture_port"])
        self.settings_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return cfg


def find_openssh_binary(name):
    cand = WIN_OPENSSH_DIR / f"{name}.exe"
    if cand.exists():
        return str(cand)
    found = shutil.which(name)
    if found:
        return found
    raise SshError(f"未找到 OpenSSH 工具: {name}")


def _flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def fetch_host_fingerprint(host, port=22, timeout=8):
    keyscan, keygen = find_openssh_binary("ssh-keyscan"), find_openssh_binary("ssh-keygen")
    proc = subprocess.run([keyscan, "-T", str(int(timeout)), "-p", str(int(port)), host], capture_output=True, text=True, timeout=timeout + 4, creationflags=_flags())
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if proc.returncode != 0 or not lines:
        raise SshError(f"无法获取 {host}:{port} SSH 主机公钥: {proc.stderr.strip() or '连接失败'}")
    fd, tmp_pub = tempfile.mkstemp(prefix="gdjt-hk-", suffix=".pub")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        fp = subprocess.run([keygen, "-lf", tmp_pub], capture_output=True, text=True, timeout=5, creationflags=_flags())
        return {"host": host, "port": int(port), "key_lines": lines, "fingerprints": [ln.strip() for ln in fp.stdout.splitlines() if ln.strip()]}
    finally:
        if os.path.exists(tmp_pub):
            os.unlink(tmp_pub)


def known_hosts_has_host(known_hosts_path, host, port=22):
    path = Path(known_hosts_path)
    if not path.exists():
        return False
    target = host if int(port) == 22 else f"[{host}]:{int(port)}"
    proc = subprocess.run([find_openssh_binary("ssh-keygen"), "-F", target, "-f", str(path)], capture_output=True, text=True, timeout=5, creationflags=_flags())
    return proc.returncode == 0 and bool(proc.stdout.strip())


def trust_host_key(known_hosts_path, key_lines, host=None, port=22):
    path = Path(known_hosts_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    target = (host or "").strip()
    target_port = f"[{target}]:{int(port)}" if target and int(port) != 22 else target
    existing = []
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip() and (not target or ln.split()[0] not in (target, target_port)):
                existing.append(ln)
    path.write_text("\n".join(existing + [ln.strip() for ln in key_lines if ln.strip()]) + "\n", encoding="utf-8")


def run_ssh_command(host, port, username, known_hosts_path, remote_command, stdin_text="", auth_mode="key", key_path="", password="", timeout=25):
    if not known_hosts_has_host(known_hosts_path, host, port):
        raise HostKeyVerificationError("尚未确认路由器 SSH 主机指纹，请先核对并信任。")
    cmd = [
        find_openssh_binary("ssh"), "-T", "-p", str(int(port)),
        "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts_path}",
    ]
    if auth_mode == "key":
        cmd.extend(["-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes"])
        if key_path:
            cmd.extend(["-i", str(key_path)])
    else:
        cmd.extend(["-o", "BatchMode=no", "-o", "PreferredAuthentications=password,keyboard-interactive"])
    cmd.extend([f"{username}@{host}", remote_command])

    env = os.environ.copy()
    askpass = None
    try:
        if auth_mode == "password":
            if not password:
                raise SshError("密码模式下必须输入路由器 SSH 密码。")
            fd, askpass = tempfile.mkstemp(prefix="gdjt-ap-", suffix=".cmd")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"@echo off\r\n<nul set /p \"={password.replace('%', '%%')}\"\r\necho.\r\n")
            env.update({"SSH_ASKPASS": askpass, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": "1"})
        return subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, creationflags=_flags())
    finally:
        if askpass and os.path.exists(askpass):
            os.unlink(askpass)


def check_router_status(host, port, username, known_hosts_path, auth_mode="key", key_path="", password=""):
    proc = run_ssh_command(host, port, username, known_hosts_path, "/usr/sbin/gdjt-ctl check-json", auth_mode=auth_mode, key_path=key_path, password=password)
    if proc.returncode != 0 and not proc.stdout.strip():
        err = proc.stderr.strip() or f"SSH 返回码 {proc.returncode}"
        raise HostKeyVerificationError("路由器 SSH 主机指纹不匹配。") if "Host key verification failed" in err else SshError(f"检查失败: {err}")
    return json.loads(proc.stdout.strip())


def push_session_candidate(host, port, username, known_hosts_path, candidate_payload, auth_mode="key", key_path="", password=""):
    proc = run_ssh_command(host, port, username, known_hosts_path, "/usr/sbin/gdjt-session-import", stdin_text=json.dumps(candidate_payload, ensure_ascii=False), auth_mode=auth_mode, key_path=key_path, password=password)
    if proc.stdout.strip():
        try:
            return proc.returncode, json.loads(proc.stdout.strip())
        except ValueError:
            pass
    err = proc.stderr.strip() or proc.stdout.strip() or f"SSH 返回码 {proc.returncode}"
    raise HostKeyVerificationError("路由器 SSH 主机指纹不匹配。") if "Host key verification failed" in err else SshError(f"同步失败: {err}")
