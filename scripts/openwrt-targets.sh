#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# shellcheck disable=SC2034
openwrt_target() {
    local version=$1
    mirror=https://downloads.openwrt.org
    extension=ipk
    sdk=''
    sdk_sha=''
    case "$version" in
        24.10.8)
            sdk="openwrt-sdk-$version-x86-64_gcc-13.3.0_musl.Linux-x86_64.tar.zst"
            sdk_sha=ac4a0405d2eea821b06f93c14ba13ffa90ad0457648903df7dde02570027ab21
            image_sha=23872c64fdb66d0765e0d17f71453a66e7a91e9ecb10606d5f738e6d166e14ae ;;
        21.02.7)
            mirror=https://archive.openwrt.org
            image_sha=39f8e1f629cfe1db985809639c2cd1de88db119544144740d968d0b6784a9d6f ;;
        *) echo "Unsupported OpenWrt version: $version" >&2; return 1 ;;
    esac
    base="$mirror/releases/$version/targets/x86/64"
    image="openwrt-$version-x86-64-generic-ext4-combined.img.gz"
}

download_checked() (
    file=$1 digest=$2 target=$3/$1
    archive=$target
    if [[ ! -f $target ]]; then
        archive=$(mktemp "$target.XXXXXX") || exit 1
        trap 'rm -f -- "$archive"' EXIT
        curl -fsSL --retry 3 --output "$archive" "$base/$file" || exit 1
    fi
    printf '%s  %s\n' "$digest" "$archive" | sha256sum --check || exit 1
    if [[ $archive != "$target" ]]; then
        mv -f -- "$archive" "$target"
    fi
)
