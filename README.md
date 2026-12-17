# 同济高等讲堂 OpenWrt 自动报名插件 (`luci-app-gdjt`)

面向 OpenWrt（针对 GL.iNet MT3600BE 原厂 OpenWrt 21.02 及 Python 3.9 优化）的同济大学研究生「高等讲堂」常驻报名与会话管理系统，配套 Windows 端免安装续期助手 `GDJT-Renew.exe`。

## 核心特性

- **路由器独立常驻**：支持 **服务 → 同济高等讲堂** LuCI 管理界面与 `procd` 进程守护（默认以非 root `gdjt` 用户 4 线程并发运行）。
- **开抢校时与对账**：持续对齐服务器时间（支持 7 位小数 ISO 时间戳），开抢倒计时自动等待提交，重启自动对账，已满讲座支持余位重开后补报。
- **闪存与隐私保护**：高频状态及运行日志写入内存盘 `/var/run/gdjt`；仅在状态真实变更时写入 `/etc/gdjt/lectures.db`；有效会话 Cookie 以 `0600` 权限原子保存至 `/etc/gdjt/session.json`，状态接口与日志全部脱敏掩码。
- **按需微信续期**：平时 Windows 电脑可完全关机；仅在首次登录或会话明确失效时，使用 `GDJT-Renew.exe` 在微信 4.2 点开讲堂完成授权，通过 OpenSSH 标准输入安全同步并自动恢复路由器服务。

## 目录结构

```text
tongji-gdjt-course-registration/
├── server/          # 路由器核心服务（Python 3.9+ 纯标准库）
├── luci-app-gdjt/   # OpenWrt LuCI 页面、UCI、procd 与 RPCD 插件
├── windows-renew/   # Windows 续期助手源码（h11 + cryptography + Tkinter）
├── scripts/         # OpenWrt IPK / Windows EXE 构建与 QEMU 21.02.7 验证脚本
├── tests/           # 单元测试与模拟学校端集成测试
└── docs/            # 安装、配置与续期说明
```

## 快速开始

1. **路由器端安装与配置**：参见 [docs/openwrt-install.md](docs/openwrt-install.md)。
   - 先执行 `opkg update`，再安装 `luci-app-gdjt_1.0.0-r1_all.ipk`。
   - 默认安装后处于**停用**与**仅观察模式（`observe`）**，默认筛选**嘉定校区 + 院级讲座**。确认配置与会话有效后切换为**自动报名（`active`）**。
2. **Windows 首次授权与失效续期**：参见 [docs/windows-renewal.md](docs/windows-renewal.md)。

## 构建与验证

```bash
# Linux 静态检查与单元测试
bash scripts/check.sh

# 编译 OpenWrt IPK（含升级包）
BUILD_UPGRADE_FIXTURE=1 bash scripts/build-openwrt.sh 24.10.8 ~/.cache/openwrt dist

# OpenWrt 21.02.7 QEMU 虚拟机生命周期与模拟续期验收
bash scripts/smoke-openwrt.sh 21.02.7 ~/.cache/openwrt \
  dist/luci-app-gdjt_1.0.0-r1_all.ipk \
  dist/upgrade/luci-app-gdjt_1.0.0-r2_all.ipk \
  /tmp/gdjt-smoke-logs
```

```powershell
# Windows 测试并打包 dist\GDJT-Renew.exe
.\scripts\build-windows.ps1
```

## 许可证与原创致谢

本项目整体采用 **GNU General Public License v3.0（GPL-3.0）** 许可证发布，详见 [LICENSE](LICENSE)。

部分核心报名逻辑衍生自 **ZhuoerYu** 原创的同济高等讲堂自动报名项目（2025–2026，MIT 许可证），其原始版权与 MIT 许可声明已完整保留在 [NOTICE](NOTICE) 中。
