"""Tkinter GUI for Tongji GDJT Windows renewal and router SSH synchronization."""
import atexit
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from gdjt_renew.capture import (
    ScopedCaptureSession,
    WindowsPacManager,
    build_pac_script,
    ensure_local_ca,
    install_ca_windows,
    is_ca_installed_windows,
    parse_candidate_file,
    secure_delete,
    uninstall_ca_windows,
)
from gdjt_renew.ssh import (
    ConfigStore,
    check_router_status,
    fetch_host_fingerprint,
    find_openssh_binary,
    push_session_candidate,
    trust_host_key,
)


def run_self_check():
    import cryptography  # noqa: F401
    import h11  # noqa: F401
    import ssl  # noqa: F401

    assert "lecture.tongji.edu.cn" in build_pac_script(18080)
    ssh_path = find_openssh_binary("ssh")
    root = tk.Tk()
    root.withdraw()
    root.update_idletasks()
    root.destroy()
    print(f"GDJT-Renew self-check OK (ssh={ssh_path})")
    return 0


class RenewApp:
    def __init__(self, root, store=None):
        self.root = root
        self.store = store or ConfigStore()
        self.cfg = self.store.load()
        self.events = queue.Queue()
        self.capture_session = None
        self.temp_candidate_paths = []
        self.current_candidate_payload = None

        if self.store.proxy_backup_path.exists():
            WindowsPacManager(self.store.proxy_backup_path).restore()
        atexit.register(self._cleanup_sensitive)

        self.root.title("同济高等讲堂 Windows 续期助手 (GDJT-Renew)")
        self.root.geometry("820x700")
        self.root.minsize(760, 620)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._poll_events()

    def _build_ui(self):
        container = ttk.Frame(self.root)
        container.pack(fill="both", expand=True, padx=10, pady=6)

        router_frame = ttk.LabelFrame(container, text="1. 路由器连接与 SSH 指纹确认")
        router_frame.pack(fill="x", pady=(0, 8))

        self.host_var = tk.StringVar(value=str(self.cfg["host"]))
        self.port_var = tk.StringVar(value=str(self.cfg["port"]))
        self.user_var = tk.StringVar(value=str(self.cfg["username"]))
        self.auth_mode_var = tk.StringVar(value=str(self.cfg["auth_mode"]))
        self.key_path_var = tk.StringVar(value=str(self.cfg["key_path"]))
        self.password_var = tk.StringVar(value="")

        row0 = ttk.Frame(router_frame)
        row0.pack(fill="x", padx=8, pady=4)
        for label, var, w in [("路由器地址:", self.host_var, 18), ("端口:", self.port_var, 6), ("用户名:", self.user_var, 10)]:
            ttk.Label(row0, text=label).pack(side="left")
            ttk.Entry(row0, textvariable=var, width=w).pack(side="left", padx=(4, 12))
        ttk.Button(row0, text="核对主机指纹", command=self._on_check_fingerprint).pack(side="left", padx=4)
        ttk.Button(row0, text="检查路由器状态", command=self._on_check_router).pack(side="left", padx=4)

        row1 = ttk.Frame(router_frame)
        row1.pack(fill="x", padx=8, pady=4)
        ttk.Label(row1, text="认证方式:").pack(side="left")
        ttk.Radiobutton(row1, text="SSH 私钥", variable=self.auth_mode_var, value="key").pack(side="left", padx=4)
        ttk.Radiobutton(row1, text="临时密码（不保存）", variable=self.auth_mode_var, value="password").pack(side="left", padx=4)
        ttk.Label(row1, text="私钥:").pack(side="left", padx=(10, 2))
        ttk.Entry(row1, textvariable=self.key_path_var, width=24).pack(side="left", padx=2)
        ttk.Button(row1, text="浏览", command=lambda: self.key_path_var.set(filedialog.askopenfilename(title="选择 SSH 私钥") or self.key_path_var.get())).pack(side="left", padx=2)
        ttk.Label(row1, text="密码:").pack(side="left", padx=(8, 2))
        ttk.Entry(row1, textvariable=self.password_var, show="*", width=14).pack(side="left", padx=2)

        self.router_status_var = tk.StringVar(value="请先核对主机指纹，再检查路由器状态。")
        ttk.Label(router_frame, textvariable=self.router_status_var, foreground="#1e3a8a", wraplength=760).pack(anchor="w", padx=8, pady=(2, 6))

        auth_frame = ttk.LabelFrame(container, text="2. 微信授权与会话获取")
        auth_frame.pack(fill="x", pady=(0, 8))
        tabs = ttk.Notebook(auth_frame)
        tabs.pack(fill="x", padx=8, pady=6)

        tab_wechat, tab_import = ttk.Frame(tabs), ttk.Frame(tabs)
        tabs.add(tab_wechat, text="Windows 微信授权抓包")
        tabs.add(tab_import, text="导入 login-candidate.json")

        ttk.Label(tab_wechat, text="1) 首次使用点击安装本地根证书 -> 2) 开始定向抓包（仅代理 lecture.tongji.edu.cn）-> 3) 在微信点开「同济大学研究生院 -> 高等讲堂」完成授权。", wraplength=750, justify="left").pack(anchor="w", padx=8, pady=4)
        btn_bar = ttk.Frame(tab_wechat)
        btn_bar.pack(fill="x", padx=8, pady=4)
        ttk.Button(btn_bar, text="安装/检查本地根证书", command=self._on_install_ca).pack(side="left", padx=(0, 6))
        ttk.Button(btn_bar, text="卸载本地根证书", command=self._on_uninstall_ca).pack(side="left", padx=(0, 12))
        self.start_cap_btn = ttk.Button(btn_bar, text="开始定向抓包 (10分钟)", command=self._on_start_capture)
        self.start_cap_btn.pack(side="left", padx=(0, 6))
        self.stop_cap_btn = ttk.Button(btn_bar, text="停止并恢复代理", command=self._on_stop_capture, state="disabled")
        self.stop_cap_btn.pack(side="left", padx=(0, 12))
        ttk.Button(btn_bar, text="紧急恢复系统代理", command=self._on_emergency_restore).pack(side="left")

        self.capture_status_var = tk.StringVar(value="等待开始抓包或导入授权文件。")
        ttk.Label(tab_wechat, textvariable=self.capture_status_var, foreground="#065f46").pack(anchor="w", padx=8, pady=(2, 6))

        ttk.Label(tab_import, text="导入已生成的 login-candidate.json 授权文件：").pack(anchor="w", padx=8, pady=6)
        file_row = ttk.Frame(tab_import)
        file_row.pack(fill="x", padx=8, pady=4)
        self.candidate_file_var = tk.StringVar(value="")
        ttk.Entry(file_row, textvariable=self.candidate_file_var, width=58).pack(side="left", padx=(0, 6))
        ttk.Button(file_row, text="选择文件", command=lambda: self.candidate_file_var.set(filedialog.askopenfilename(title="选择 login-candidate.json", filetypes=[("JSON files", "*.json")]) or self.candidate_file_var.get())).pack(side="left", padx=(0, 6))
        ttk.Button(file_row, text="加载并校验", command=self._on_load_candidate).pack(side="left")

        sync_frame = ttk.LabelFrame(container, text="3. 同步到路由器并验证恢复")
        sync_frame.pack(fill="x", pady=(0, 8))
        sync_row = ttk.Frame(sync_frame)
        sync_row.pack(fill="x", padx=8, pady=6)
        self.push_btn = ttk.Button(sync_row, text="通过 SSH 同步会话到路由器并验证", command=self._on_push_session, state="disabled")
        self.push_btn.pack(side="left", padx=(0, 10))
        ttk.Button(sync_row, text="清理临时文件并退出", command=self._on_close).pack(side="left")
        self.candidate_ready_var = tk.StringVar(value="尚未准备好待同步的会话。")
        ttk.Label(sync_row, textvariable=self.candidate_ready_var, foreground="#374151").pack(side="left", padx=12)

        log_frame = ttk.LabelFrame(container, text="运行记录（敏感数据已自动屏蔽）")
        log_frame.pack(fill="both", expand=True)
        self.log_box = scrolledtext.ScrolledText(log_frame, height=12, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True, padx=8, pady=6)
        self._append_log("助手已就绪。日常扫描与报名由路由器自动完成，仅首次登录或失效时运行本工具。")

    def _append_log(self, msg):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _params(self):
        cfg = self.store.save({
            "host": self.host_var.get().strip(),
            "port": int(self.port_var.get().strip() or "22"),
            "username": self.user_var.get().strip() or "root",
            "auth_mode": self.auth_mode_var.get(),
            "key_path": self.key_path_var.get().strip(),
            "capture_port": self.cfg.get("capture_port", 18080),
        })
        return cfg, self.password_var.get()

    def _on_load_candidate(self):
        path = self.candidate_file_var.get().strip()
        if not path:
            return
        try:
            self.current_candidate_payload = parse_candidate_file(path)
        except Exception as exc:
            messagebox.showerror("格式无效", f"无法解析授权文件：{exc}")
            return
        self.candidate_ready_var.set("已加载授权文件，可点击「通过 SSH 同步」。")
        self.push_btn.configure(state="normal")
        self._append_log(f"已加载授权文件：{Path(path).name}。")

    def _on_check_fingerprint(self):
        cfg, _ = self._params()
        threading.Thread(target=lambda: self._bg(lambda: ("fingerprint", (cfg, fetch_host_fingerprint(cfg["host"], cfg["port"])))), daemon=True).start()

    def _on_check_router(self):
        cfg, pw = self._params()
        self.router_status_var.set("正在检查路由器状态…")
        threading.Thread(target=lambda: self._bg(lambda: ("router_status", check_router_status(cfg["host"], cfg["port"], cfg["username"], self.store.known_hosts_path, cfg["auth_mode"], cfg["key_path"], pw))), daemon=True).start()

    def _bg(self, fn):
        try:
            self.events.put(fn())
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _on_install_ca(self):
        try:
            _, _, ca_path, _ = ensure_local_ca(self.store.ca_dir)
            if is_ca_installed_windows(ca_path):
                messagebox.showinfo("证书状态", "本地抓包根证书已安装就绪。")
                return
            install_ca_windows(ca_path)
            self._append_log("已安装本地抓包根证书。")
            messagebox.showinfo("成功", "本地抓包根证书已安装。")
        except Exception as exc:
            messagebox.showerror("证书安装失败", str(exc))

    def _on_uninstall_ca(self):
        try:
            _, _, ca_path, _ = ensure_local_ca(self.store.ca_dir)
            uninstall_ca_windows(ca_path)
            self._append_log("已卸载本地抓包根证书。")
        except Exception as exc:
            messagebox.showerror("卸载失败", str(exc))

    def _on_start_capture(self):
        if self.capture_session is not None:
            return
        try:
            _, _, ca_path, _ = ensure_local_ca(self.store.ca_dir)
            if not is_ca_installed_windows(ca_path):
                if messagebox.askyesno("需要安装本地根证书", "抓包前需安装本地根证书至当前用户，是否安装？"):
                    install_ca_windows(ca_path)
                else:
                    return
        except Exception as exc:
            messagebox.showerror("证书检查失败", str(exc))
            return

        self.start_cap_btn.configure(state="disabled")
        self.stop_cap_btn.configure(state="normal")
        self.capture_status_var.set("正在启动 PAC 定向抓包…")

        def worker():
            sess = ScopedCaptureSession(self.store.ca_dir, self.store.temp_dir, on_event=lambda k, d: self.events.put(("capture_event", (k, d))), manage_system_proxy=True, proxy_backup_path=self.store.proxy_backup_path)
            self.capture_session = sess
            try:
                info = sess.start()
                self.events.put(("log", f"PAC 已就绪 (127.0.0.1:{info['proxy_port']})，请在微信访问高等讲堂。"))
                self.events.put(("capture_status", "等待微信访问高等讲堂…"))
                if sess.wait(timeout=600) and sess.candidate_data:
                    if sess.candidate_path:
                        self.temp_candidate_paths.append(sess.candidate_path)
                    self.events.put(("captured_success", sess.candidate_data))
                else:
                    self.events.put(("capture_timeout", sess.diagnostics))
            except Exception as exc:
                self.events.put(("error", f"抓包异常：{exc}"))
            finally:
                sess.stop()
                self.capture_session = None
                self.events.put(("capture_stopped", None))

        threading.Thread(target=worker, daemon=True).start()

    def _on_stop_capture(self):
        if self.capture_session is not None:
            self.capture_session.done_event.set()
            self._append_log("已停止抓包并恢复系统代理。")

    def _on_emergency_restore(self):
        WindowsPacManager(self.store.proxy_backup_path).restore()
        self._append_log("已还原 WinINET 系统代理。")
        messagebox.showinfo("已恢复", "系统代理设置已还原。")

    def _on_push_session(self):
        if not self.current_candidate_payload:
            return
        cfg, pw = self._params()
        payload = self.current_candidate_payload
        self.push_btn.configure(state="disabled")
        self._append_log("正在通过 SSH 向路由器同步会话并验证…")

        def worker():
            try:
                res = push_session_candidate(cfg["host"], cfg["port"], cfg["username"], self.store.known_hosts_path, payload, cfg["auth_mode"], cfg["key_path"], pw)
                self.events.put(("push_result", res))
            except Exception as exc:
                self.events.put(("error", f"SSH 同步失败：{exc}"))
                self.events.put(("enable_push", None))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "log":
                    self._append_log(data)
                elif kind == "error":
                    self._append_log("错误: " + str(data))
                    messagebox.showerror("操作提示", str(data))
                elif kind == "fingerprint":
                    cfg, info = data
                    if messagebox.askyesno("确认路由器 SSH 主机指纹", f"路由器 {cfg['host']}:{cfg['port']} 公钥指纹：\n\n" + "\n".join(info["fingerprints"]) + "\n\n确认信任并保存？"):
                        trust_host_key(self.store.known_hosts_path, info["key_lines"], cfg["host"], cfg["port"])
                        self._append_log(f"已信任 {cfg['host']}:{cfg['port']} 主机指纹。")
                elif kind == "router_status":
                    chk = data.get("check") or {}
                    msg = f"服务：{'运行中' if data.get('running') else '未运行'} | 模式：{data.get('mode')} | 网络：{chk.get('network') or data.get('network')} | 会话：{chk.get('authentication') or data.get('authentication')} | 学号：{chk.get('student_id') or data.get('student_id') or '—'}"
                    self.router_status_var.set(msg)
                    self._append_log("路由器状态：" + msg)
                elif kind == "capture_event":
                    ename, detail = data
                    if ename == "connect_seen":
                        self._append_log(f"检测到访问域名：{detail}")
                    elif ename == "tls_error":
                        self._append_log(f"TLS 握手异常：{detail}")
                    elif ename == "studentwx_seen":
                        self._append_log(f"观测到讲堂业务请求：{detail}")
                    elif ename == "studentwx_skipped":
                        self._append_log(f"跳过未达标响应：{detail}")
                elif kind == "capture_status":
                    self.capture_status_var.set(data)
                elif kind == "captured_success":
                    self.current_candidate_payload = data
                    self.capture_status_var.set("已成功捕获有效讲堂会话，系统代理已自动恢复。")
                    self.candidate_ready_var.set("会话已就绪，请点击「通过 SSH 同步」。")
                    self.push_btn.configure(state="normal")
                    self._append_log("捕获成功：已取得讲堂会话。")
                elif kind == "capture_timeout":
                    if not data.get("captured"):
                        self.capture_status_var.set(f"未捕获到会话（讲堂请求: {data.get('studentwx_seen', 0)}）。")
                elif kind == "capture_stopped":
                    self.start_cap_btn.configure(state="normal")
                    self.stop_cap_btn.configure(state="disabled")
                elif kind == "enable_push":
                    self.push_btn.configure(state="normal")
                elif kind == "push_result":
                    rc, res = data
                    if rc == 0 and res.get("ok"):
                        sid = res.get("student_id") or "已确认"
                        self._append_log(f"续期成功！学号：{sid}，路由器已验证并恢复运行。")
                        self.candidate_ready_var.set(f"同步成功（学号 {sid}）")
                        self._cleanup_sensitive()
                        messagebox.showinfo("续期成功", f"路由器已验证并启用新会话（学号：{sid}），临时文件已清理。")
                    else:
                        self.push_btn.configure(state="normal")
                        msg = res.get("message") or "校验失败"
                        self._append_log(f"路由器拒绝该会话（已保留原会话）：{msg}")
                        messagebox.showerror("校验失败", msg)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _cleanup_sensitive(self):
        for p in list(self.temp_candidate_paths):
            secure_delete(p)
        self.temp_candidate_paths.clear()
        self.current_candidate_payload = None
        if self.capture_session is not None:
            self.capture_session.done_event.set()
            self.capture_session.stop()
            self.capture_session = None
        if self.store.proxy_backup_path.exists():
            WindowsPacManager(self.store.proxy_backup_path).restore()

    def _on_close(self):
        self._cleanup_sensitive()
        self.root.destroy()


def run_gui():
    root = tk.Tk()
    RenewApp(root)
    root.mainloop()
    return 0
