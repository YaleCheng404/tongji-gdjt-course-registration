# SPDX-License-Identifier: GPL-3.0-only
include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-gdjt
PKG_VERSION:=1.0.0
PKG_RELEASE:=1
PKG_LICENSE:=GPL-3.0-only
PKG_LICENSE_FILES:=LICENSE NOTICE

include $(INCLUDE_DIR)/package.mk

define Package/luci-app-gdjt
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=Tongji Graduate Lecture Hall (GDJT) auto-registration
  URL:=https://github.com/YaleCheng404/tongji-gdjt-course-registration
  PKGARCH:=all
  DEPENDS:=+luci-base +python3-light +python3-urllib +python3-email +python3-openssl +python3-sqlite3 +python3-codecs +python3-logging +python3-multiprocessing +ca-bundle
endef

define Package/luci-app-gdjt/description
  OpenWrt LuCI and procd service for Tongji University Graduate Lecture Hall
  monitoring, automatic registration, reconciliation, and session management.
endef

define Package/luci-app-gdjt/conffiles
/etc/config/gdjt
endef

define Build/Prepare
endef

define Build/Configure
endef

define Build/Compile
endef

define Package/luci-app-gdjt/install
	$(INSTALL_DIR) $(1)/www $(1)/usr/lib/gdjt $(1)/etc/gdjt
	$(CP) ./root/* $(1)/
	$(CP) ./htdocs/* $(1)/www/
	$(CP) ./pycore/*.py $(1)/usr/lib/gdjt/
	find $(1) -type d -exec chmod 0755 {} +
	find $(1) -type f -exec chmod 0644 {} +
	chmod 0700 $(1)/etc/gdjt
	chmod 0644 $(1)/etc/config/gdjt
	chmod 0755 $(1)/etc/init.d/gdjt $(1)/usr/libexec/rpcd/gdjt \
		$(1)/usr/sbin/gdjt-daemon $(1)/usr/sbin/gdjt-session-import $(1)/usr/sbin/gdjt-ctl
endef

define Package/luci-app-gdjt/postinst
#!/bin/sh
[ -z "$${IPKG_INSTROOT}" ] || exit 0
if [ -r /lib/functions.sh ]; then
	. /lib/functions.sh
	group_exists gdjt || group_add gdjt 520 || true
	user_exists gdjt || user_add gdjt 520 520 || true
fi
mkdir -p /etc/gdjt /var/run/gdjt
if grep -q '^gdjt:' /etc/passwd 2>/dev/null; then
	chown gdjt:gdjt /etc/gdjt /var/run/gdjt
	for f in /etc/gdjt/session.json /etc/gdjt/session.json.bak /etc/gdjt/lectures.db; do
		[ -e "$$f" ] && chown gdjt:gdjt "$$f" && chmod 0600 "$$f"
	done
fi
chmod 0700 /etc/gdjt || exit 1
chmod 0750 /var/run/gdjt || exit 1
chmod 0644 /etc/config/gdjt || exit 1
rm -f /tmp/luci-indexcache /tmp/luci-indexcache.*
/etc/init.d/rpcd reload >/dev/null 2>&1 || /etc/init.d/rpcd restart >/dev/null 2>&1 || true
/etc/init.d/gdjt enable >/dev/null 2>&1 || true
if [ "$${PKG_UPGRADE:-0}" = 1 ] && [ "$$(uci -q get gdjt.main.enabled)" = 1 ]; then
	/etc/init.d/gdjt restart >/dev/null 2>&1 || true
fi
exit 0
endef

define Package/luci-app-gdjt/prerm
#!/bin/sh
[ -z "$${IPKG_INSTROOT}" ] || exit 0
[ "$${PKG_UPGRADE:-0}" != 1 ] || exit 0
/etc/init.d/gdjt stop >/dev/null 2>&1 || true
/etc/init.d/gdjt disable >/dev/null 2>&1 || true
exit 0
endef

define Package/luci-app-gdjt/postrm
#!/bin/sh
[ -z "$${IPKG_INSTROOT}" ] || exit 0
[ "$${PKG_UPGRADE:-0}" != 1 ] || exit 0
rm -rf /var/run/gdjt
rm -f /tmp/luci-indexcache /tmp/luci-indexcache.*
/etc/init.d/rpcd reload >/dev/null 2>&1 || /etc/init.d/rpcd restart >/dev/null 2>&1 || true
exit 0
endef

$(eval $(call BuildPackage,luci-app-gdjt))
