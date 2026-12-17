#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

cd "$(dirname -- "$0")/.."

shell_files=(
    "luci-app-gdjt/root/etc/init.d/gdjt"
    "luci-app-gdjt/root/usr/libexec/rpcd/gdjt"
)
shellcheck -s sh "${shell_files[@]}"
shellcheck -x scripts/*.sh

for file in "${shell_files[@]}"; do
    busybox ash -n "$file"
done

for file in luci-app-gdjt/root/usr/share/luci/menu.d/*.json luci-app-gdjt/root/usr/share/rpcd/acl.d/*.json; do
    python3 -m json.tool "$file" >/dev/null
done

python3 -B -m py_compile server/*.py \
    luci-app-gdjt/root/usr/sbin/gdjt-daemon \
    luci-app-gdjt/root/usr/sbin/gdjt-session-import \
    luci-app-gdjt/root/usr/sbin/gdjt-ctl \
    windows-renew/main.py \
    windows-renew/gdjt_renew/*.py

if command -v node >/dev/null 2>&1; then
    node --check luci-app-gdjt/htdocs/luci-static/resources/view/gdjt.js
fi

PYTHONPATH=server:windows-renew python3 -B -m unittest discover -s tests -v
