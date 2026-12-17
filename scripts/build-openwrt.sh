#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

if [[ $# != 3 ]]; then
    echo "Usage: bash $0 <OpenWrt SDK version> <SDK download cache> <output directory>" >&2
    exit 2
fi

repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=scripts/openwrt-targets.sh
source "$repo/scripts/openwrt-targets.sh"
openwrt_target "$1"
: "${sdk:?No SDK configured for this version}"
mkdir -p "$2" "$3"
cache=$(realpath -- "$2")
out=$(realpath -- "$3")

work=$(mktemp -d -t gdjt-sdk.XXXXXX)
trap 'rm -rf -- "$work"' EXIT

download_checked "$sdk" "$sdk_sha" "$cache"
tar --zstd -xf "$cache/$sdk" -C "$work" --strip-components=1
cd -- "$work"

for _ in 1 2 3; do
    if ./scripts/feeds update packages luci; then
        break
    fi
    rm -rf feeds/packages feeds/luci
    sleep 2
done
./scripts/feeds install luci-base python3

name=luci-app-gdjt
cp -R "$repo/$name" package/
cp "$repo/LICENSE" "$repo/NOTICE" "package/$name/"
mkdir -p "package/$name/pycore"
for mod in gdjt_client.py session.py gdjt_service.py; do
    install -m 0644 "$repo/server/$mod" "package/$name/pycore/$mod"
done

printf 'CONFIG_PACKAGE_%s=m\n' "$name" > .config
make defconfig

make -C "package/$name" TOPDIR="$work" V=s compile
version=$(sed -n 's/^PKG_VERSION:=//p' "package/$name/Makefile")
release=$(sed -n 's/^PKG_RELEASE:=//p' "package/$name/Makefile")
artifact="${name}_${version}-r${release}_all.ipk"

packages=bin/packages/x86_64/base
install -m 0644 "$packages/$artifact" "$out/"
if [[ ${BUILD_UPGRADE_FIXTURE:-0} == 1 ]]; then
    upgrade=$((release + 1))
    make -C "package/$name" TOPDIR="$work" V=s clean
    make -C "package/$name" TOPDIR="$work" V=s PKG_RELEASE="$upgrade" compile
    mkdir -p "$out/upgrade"
    install -m 0644 "$packages/${artifact/-r$release/-r$upgrade}" "$out/upgrade/"
fi
