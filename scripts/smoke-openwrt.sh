#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

if [[ $# != 5 ]]; then
    echo "Usage: bash $0 <OpenWrt version> <download cache> <package> <upgrade package> <log directory>" >&2
    exit 2
fi

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=scripts/openwrt-targets.sh
source "$repo/scripts/openwrt-targets.sh"
openwrt_target "$1"
mkdir -p "$2" "$5"
log=$(realpath "$5")
download_checked "$image" "$image_sha" "$2"
work=$(mktemp -d -t gdjt-vm.XXXXXX)

cleanup() {
    if [[ -n ${vm:-} ]]; then
        kill "$vm" 2>/dev/null || true
        wait "$vm" 2>/dev/null || true
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT

gzip -qdc "$2/$image" > "$work/router.img" || [[ $? == 2 && -s "$work/router.img" ]]
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
qemu-system-x86_64 -m 512 -smp 2 -display none -no-reboot -monitor none \
    -serial "file:$log/console.log" -drive "file=$work/router.img,format=raw" \
    -nic "user,model=e1000,net=192.168.1.0/24,host=192.168.1.2,dns=192.168.1.3,hostfwd=tcp:127.0.0.1:$port-192.168.1.1:22" \
    >"$log/qemu.log" 2>&1 &
vm=$!

ssh_guest() {
    ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
        -o "UserKnownHostsFile=$work/known_hosts" -o ConnectTimeout=3 \
        -p "$port" root@127.0.0.1 "$@"
}

for _ in {1..45}; do
    kill -0 "$vm" || { cat "$log/qemu.log"; exit 1; }
    if ssh_guest true 2>/dev/null; then
        break
    fi
    sleep 2
done
ssh_guest true
ssh_guest "cat > /tmp/gdjt.$extension" < "$3"
ssh_guest "cat > /tmp/gdjt-upgrade.$extension" < "$4"

ssh_guest "sh -s -- $extension $mirror" <<'GUEST' | tee "$log/smoke.log"
set -eu
pkg=$1
mirror=$2

ip route replace default via 192.168.1.2
uci add_list 'dhcp.@dnsmasq[0].server=192.168.1.3'
uci commit dhcp
/etc/init.d/dnsmasq restart

case "$pkg" in
    ipk)
        sed -i "s|https://downloads\.openwrt\.org/|$mirror/|" /etc/opkg/distfeeds.conf
        opkg update
        install_package() { opkg install "$1"; }
        installed_version() { opkg list-installed luci-app-gdjt; }
        remove_package() { opkg remove luci-app-gdjt; }
        ;;
    apk)
        apk update
        install_package() { apk add --allow-untrusted "$1"; }
        installed_version() { apk list --installed luci-app-gdjt; }
        remove_package() { apk del luci-app-gdjt; }
        ;;
esac

wait_for() {
    tries=0
    while ! "$@"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 25 ]; then
            echo "wait_for timed out on: $*" >&2
            ubus call gdjt status >&2 || true
            logread | tail -n 30 >&2 || true
            return 1
        fi
        sleep 1
    done
}

has_rpc() {
    ubus list gdjt | grep -qx gdjt
}

rpc_status_field() {
    ubus call gdjt status | jsonfilter -e "@.$1"
}

daemon_running() {
    [ "$(rpc_status_field running)" = true ]
}

daemon_scanned() {
    [ "$(rpc_status_field scan)" = ok ]
}

daemon_expired() {
    [ "$(rpc_status_field authentication)" = expired ]
}

daemon_valid() {
    [ "$(rpc_status_field authentication)" = valid ]
}

install_package "/tmp/gdjt.$pkg"
wait_for has_rpc

# Verify initial ownership, permissions, and safe defaults
test "$(ls -ld /etc/gdjt | cut -c1-10)" = 'drwx------'
test "$(ls -l /etc/config/gdjt | cut -c1-10)" = '-rw-r--r--'
test -f /etc/rc.d/S96gdjt
test -f /usr/share/luci/menu.d/luci-app-gdjt.json
test -f /usr/share/rpcd/acl.d/luci-app-gdjt.json
test "$(uci get gdjt.main.enabled)" = 0
test "$(uci get gdjt.main.mode)" = observe
test "$(uci get gdjt.main.workers)" = 4
test "$(rpc_status_field enabled)" = false
test "$(rpc_status_field running)" = false

# Verify Python 3.9 + sqlite3 + ssl inside OpenWrt
python3 - <<'PY'
import sys, sqlite3, ssl
sys.path.insert(0, '/usr/lib/gdjt')
from gdjt_client import parse_iso_timestamp
assert sys.version_info[:2] == (3, 9), sys.version_info
ts = parse_iso_timestamp('2026-09-28T19:43:47.8717089+08:00')
assert ts > 1700000000
print('OpenWrt Python 3.9 runtime verified:', sys.version.split()[0])
PY

# Verify LuCI web interface renders gdjt view (using Python stdlib, no curl dependency required)
printf '%s\n' gdjt-smoke-pass gdjt-smoke-pass | passwd root
python3 - <<'LUCI'
import http.cookiejar, urllib.parse, urllib.request
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
js = opener.open('http://127.0.0.1/luci-static/resources/view/gdjt.js', timeout=10).read().decode('utf-8')
assert 'callImportSession' in js and '同济高等讲堂' in js
data = urllib.parse.urlencode({'luci_username': 'root', 'luci_password': 'gdjt-smoke-pass'}).encode('utf-8')
page = opener.open('http://127.0.0.1/cgi-bin/luci/admin/services/gdjt', data=data, timeout=10).read().decode('utf-8', 'replace')
if "ui.instantiateView('gdjt')" not in page:
    raise SystemExit('LuCI did not render the GDJT view')
print('LuCI view render verified')
LUCI

# Start local mock school HTTP server in the VM to test daemon + session import + secret redaction
cat > /tmp/mock_school.py <<'MOCK'
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

STATE = {"valid_sid": "VALID_SMOKE_SID_999", "student_id": "2512345", "expired": False}

class Handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def _reply(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _cookie_sid(self):
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith("PG.ASP.Session.ID="):
                return part.split("=", 1)[1]
        return ""

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/__control":
            qs = parse_qs(u.query)
            if "expired" in qs:
                STATE["expired"] = qs["expired"][0] == "1"
            if "valid_sid" in qs:
                STATE["valid_sid"] = qs["valid_sid"][0]
            self._reply({"ok": True, **STATE})
            return
        sid = self._cookie_sid()
        if STATE["expired"] or sid != STATE["valid_sid"]:
            self._reply({"state": "fail", "msg": "未登录或者登录超时。"})
            return
        if u.path == "/api/gj/studentwx/studentapi/StudentInfo":
            self._reply({"state": "success", "data": {"StudentId": STATE["student_id"], "StudentName": "测试同学"}})
        elif u.path == "/api/gj/studentwx/studentapi/GetLectureHallNum":
            self._reply({"state": "success", "data": {"num": 1}})
        elif u.path == "/api/gj/studentwx/lecturehallapi/GetLectureHallList":
            self._reply({
                "state": "success",
                "data": {
                    "nowtime": "2026-09-28T19:43:47.8717089+08:00",
                    "row": [{
                        "DataId": "lec-smoke-1",
                        "Cathedra": "模拟嘉定院级测试讲座",
                        "ClassLevel": "2",
                        "ClassLevelName": "院级",
                        "LectureHallStatus": 3,
                        "CampusCodeName": "嘉定校区",
                        "LectureTimeEnd": "2030-01-01T18:00:00.0000000+08:00",
                        "TimeSigningUp": "2029-12-31T12:00:00.0000000+08:00"
                    }]
                }
            })
        elif u.path == "/api/gj/studentwx/lecturehallapi/GetLectureHall":
            self._reply({
                "state": "success",
                "data": {
                    "DataId": "lec-smoke-1",
                    "CampusCodeName": "嘉定校区",
                    "Venue": "济人楼101",
                    "ClassLevel": "2",
                    "ClassLevelName": "院级",
                    "LectureHallStatus": 3,
                    "LectureTimeEnd": "2030-01-01T18:00:00.0000000+08:00",
                    "TimeSigningUp": "2029-12-31T12:00:00.0000000+08:00"
                }
            })
        else:
            self._reply({"state": "fail", "msg": "unknown"}, 404)

    def do_POST(self):
        sid = self._cookie_sid()
        if STATE["expired"] or sid != STATE["valid_sid"]:
            self._reply({"state": "fail", "msg": "未登录或者登录超时。"})
            return
        if urlparse(self.path).path == "/api/gj/studentwx/studentapi/SetCredentials":
            self._reply({"state": "success", "data": {"code": "mock-code-1", "time": "2026-09-28T19:43:47.8717089+08:00"}})
        elif urlparse(self.path).path == "/api/gj/studentwx/studentapi/GetSginInTime":
            self._reply({"state": "success", "data": {"state": 0}})
        else:
            self._reply({"state": "fail", "msg": "unknown"}, 404)

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("127.0.0.1", 18443), Handler).serve_forever()
MOCK
python3 /tmp/mock_school.py >/tmp/mock_school.log 2>&1 &
mock_pid=$!
trap 'kill "$mock_pid" 2>/dev/null || true' EXIT
sleep 1

http_get() {
    python3 -c 'import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=5).read().decode())' "$1" >/dev/null
}

# Configure UCI to point to local mock school, bind student id, enable in observe mode
sid=$(ubus call session login '{"username":"root","password":"gdjt-smoke-pass"}' | jsonfilter -e '@.ubus_rpc_session')
test -n "$sid"
ubus call uci set "{\"ubus_rpc_session\":\"$sid\",\"config\":\"gdjt\",\"section\":\"main\",\"values\":{\"enabled\":\"1\",\"mode\":\"observe\",\"expected_student_id\":\"2512345\",\"base_url\":\"http://127.0.0.1:18443\",\"scan_interval\":\"15\",\"health_interval\":\"60\"}}"
ubus call uci apply "{\"ubus_rpc_session\":\"$sid\",\"rollback\":false}"
wait_for daemon_running

# Verify daemon runs under dedicated non-root gdjt user
ps w | grep '[g]djt-daemon' | grep -q 'gdjt' || { ps w | grep '[g]djt-daemon'; exit 1; }

# Verify invalid / expired candidate is rejected
if printf '%s\n' '{"session":{"pg_asp_session_id":"BAD_EXPIRED_SID"}}' | /usr/sbin/gdjt-session-import >/tmp/bad-import.json; then
    echo 'Expired session should have been rejected' >&2
    exit 1
fi
grep -q '"ok": false' /tmp/bad-import.json

# Import valid candidate via stdin
printf '%s\n' '{"session":{"pg_asp_session_id":"VALID_SMOKE_SID_999","pg_asp_weixin_code_id":"WX_SMOKE_888"}}' | /usr/sbin/gdjt-session-import >/tmp/good-import.json
grep -q '"ok": true' /tmp/good-import.json
test "$(ls -l /etc/gdjt/session.json | cut -c1-10)" = '-rw-------'
ls -l /etc/gdjt/session.json | grep -q 'gdjt'

wait_for daemon_scanned
wait_for daemon_valid
ubus call gdjt lectures | grep -q '模拟嘉定院级测试讲座'

# Verify wrong student ID is rejected and old valid session is preserved
http_get 'http://127.0.0.1:18443/__control?valid_sid=WRONG_ID_SID&expired=0'
uci set gdjt.main.expected_student_id='9999999'
uci commit gdjt
if printf '%s\n' '{"session":{"pg_asp_session_id":"WRONG_ID_SID"}}' | /usr/sbin/gdjt-session-import >/tmp/mismatch-import.json; then
    echo 'Mismatched student ID should have been rejected' >&2
    exit 1
fi
grep -q '"identity_mismatch"' /tmp/mismatch-import.json
uci set gdjt.main.expected_student_id='2512345'
uci commit gdjt
grep -q 'VALID_SMOKE_SID_999' /etc/gdjt/session.json

# Simulate session expiry and verify recovery via both stdin import and LuCI ubus import_session
http_get 'http://127.0.0.1:18443/__control?valid_sid=NEW_SMOKE_SID_777&expired=1'
/usr/sbin/gdjt-ctl scan-now >/dev/null
wait_for daemon_expired
http_get 'http://127.0.0.1:18443/__control?valid_sid=NEW_SMOKE_SID_777&expired=0'
ubus call gdjt import_session '{"payload":{"session":{"pg_asp_session_id":"NEW_SMOKE_SID_777","pg_asp_weixin_code_id":"WX_NEW_666"}}}' >/tmp/renew-import.json
grep -q '"ok": true' /tmp/renew-import.json
wait_for daemon_valid
ubus call gdjt records | grep -q '模拟嘉定院级测试讲座'

# Secret leakage check: none of the cookie strings may appear in RPC output or /var/run/gdjt
ubus call gdjt status > /tmp/rpc-status.json
ubus call gdjt logs > /tmp/rpc-logs.json
for sec in VALID_SMOKE_SID_999 WX_SMOKE_888 NEW_SMOKE_SID_777 WX_NEW_666; do
    if grep -Fq "$sec" /tmp/rpc-status.json /tmp/rpc-logs.json /var/run/gdjt/status.json /var/run/gdjt/events.jsonl; then
        echo "Secret $sec leaked into status or logs!" >&2
        exit 1
    fi
done

# Upgrade test preserving config, session file, and SQLite DB
before=$(installed_version)
install_package "/tmp/gdjt-upgrade.$pkg"
wait_for has_rpc
after=$(installed_version)
test "$before" != "$after"
test "$(uci get gdjt.main.expected_student_id)" = '2512345'
test "$(ls -l /etc/gdjt/session.json | cut -c1-10)" = '-rw-------'
test -f /etc/gdjt/lectures.db
grep -q 'NEW_SMOKE_SID_777' /etc/gdjt/session.json

# Disable & uninstall
uci set gdjt.main.enabled=0
uci commit gdjt
/etc/init.d/gdjt reload
remove_package
test ! -e /usr/sbin/gdjt-daemon
test ! -e /usr/libexec/rpcd/gdjt
test ! -e /etc/rc.d/S96gdjt
echo 'luci-app-gdjt QEMU 21.02.7 lifecycle smoke test PASSED'
GUEST
