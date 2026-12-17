# OpenWrt 安装与配置指南

## 1. 软件依赖

适用于 OpenWrt 21.02 及以上固件（已适配 GL.iNet MT3600BE 原厂固件 Python 3.9）：
`luci-base`、`python3-light`、`python3-urllib`、`python3-email`、`python3-openssl`、`python3-sqlite3`、`python3-codecs`、`python3-logging`、`python3-multiprocessing`、`ca-bundle`。

## 2. 安装步骤

1. 核对安装包哈希（对照 `SHA256SUMS`）：
   ```powershell
   Get-FileHash .\dist\luci-app-gdjt_1.0.0-r1_all.ipk -Algorithm SHA256
   ```
2. 上传 `luci-app-gdjt_1.0.0-r1_all.ipk` 至路由器 `/tmp/`，在已联网状态下更新源并安装（若通过 LuCI **系统 → 软件包** 安装，请先点击「更新列表」再上传安装包）：
   ```sh
   opkg update
   opkg install /tmp/luci-app-gdjt_1.0.0-r1_all.ipk
   ```
3. 默认权限与配置：
   - `/etc/config/gdjt`（`0644`，不含任何凭据）：`enabled='0'`、`mode='observe'`、`campuses='嘉定'`、`levels='院级'`、`workers='4'`。
   - `/etc/gdjt`（`0700`，属主 `gdjt:gdjt`）：存放 `session.json`（`0600`）与 `lectures.db`（`0600`）。

## 3. LuCI 管理页面

打开 **服务 → 同济高等讲堂**：

- **运行状态**：查看服务运行状态、校园网连通性、登录态、绑定的学号、上次扫描及下次待抢时间。
- **报名设置**：启停服务、切换「仅观察 / 自动报名」、多选校区（嘉定/四平路/沪西/沪北）与讲座级别（院级/校级），建议填写「绑定学号」防止误覆盖。
- **登录管理**：检查会话、查看服务端自动刷新次数，或直接上传导入本地 `login-candidate.json`。
- **讲座列表 / 报名记录 / 运行日志**：查看发现的讲座、分类报名状态及脱敏运行事件。

## 4. 升级与卸载

```sh
# 升级（保留 /etc/config/gdjt、/etc/gdjt/session.json 与 lectures.db）
opkg install /tmp/luci-app-gdjt_<版本>_all.ipk

# 卸载
opkg remove luci-app-gdjt
```
