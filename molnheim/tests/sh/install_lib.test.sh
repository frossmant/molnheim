#!/usr/bin/env bash
# Modified for Molnheim.
# Unit tests for conf/install-lib.sh, run by molnheim/tests/test_install_lib.py:
# bash molnheim/tests/sh/install_lib.test.sh conf/install-lib.sh
set -u
# shellcheck source=/dev/null
. "$1"

file_mode() {
  if [[ $OSTYPE == darwin* ]]; then
    stat -f %Lp "$1"
  else
    stat -c %a "$1"
  fi
}

fail=0
check() { if eval "$2"; then echo "ok - $1"; else echo "NOT ok - $1"; fail=1; fi; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# molnheim_ensure_secret_key: creates, keeps, mode 600, regenerates when empty
molnheim_ensure_secret_key "$tmp/data"
check "secret key created" "[ -s '$tmp/data/secret_key' ]"
check "secret key mode 600" "[ \"\$(file_mode '$tmp/data/secret_key')\" = 600 ]"
first="$(cat "$tmp/data/secret_key")"
molnheim_ensure_secret_key "$tmp/data"
check "existing key kept" "[ \"\$(cat '$tmp/data/secret_key')\" = \"$first\" ]"
: > "$tmp/data/secret_key"   # truncate
molnheim_ensure_secret_key "$tmp/data"
check "empty key regenerated" "[ -s '$tmp/data/secret_key' ]"
check "data dir is 700" "[ \"\$(file_mode '$tmp/data')\" = 700 ]"
rm "$tmp/data/secret_key"
check "fails when python cannot run" "! molnheim_ensure_secret_key '$tmp/data' no-such-python 2>/dev/null"

# molnheim_ensure_local_settings: writes once, mode 600, keeps on re-run
check "local settings return 0 on create" "echo FIRST | molnheim_ensure_local_settings '$tmp/data' >/dev/null"
check "local settings written" "[ \"\$(cat '$tmp/data/local_settings.py')\" = FIRST ]"
check "local settings mode 600" "[ \"\$(file_mode '$tmp/data/local_settings.py')\" = 600 ]"
check "local settings return 1 when present" "! echo SECOND | molnheim_ensure_local_settings '$tmp/data' >/dev/null"
check "existing local settings kept" "[ \"\$(cat '$tmp/data/local_settings.py')\" = FIRST ]"
# a directory where the part file goes: the write fails, for root too
mkdir -p "$tmp/ro/local_settings.py.part"
molnheim_ensure_local_settings "$tmp/ro" < /dev/null 2>/dev/null; rc=$?
check "a failed write returns 2 and leaves no file" "[ $rc = 2 ] && [ ! -e '$tmp/ro/local_settings.py' ]"

# molnheim_harden_modes
mkdir -p "$tmp/app/data"
echo x > "$tmp/app/db.sqlite3"
echo k > "$tmp/app/data/secret_key"; echo s > "$tmp/app/data/local_settings.py"; chmod 644 "$tmp/app/data/local_settings.py"
molnheim_harden_modes "$tmp/app/db.sqlite3" "$tmp/app/data"
check "local settings 600" "[ \"\$(file_mode '$tmp/app/data/local_settings.py')\" = 600 ]"
check "db 600" "[ \"\$(file_mode '$tmp/app/db.sqlite3')\" = 600 ]"
check "data 700" "[ \"\$(file_mode '$tmp/app/data')\" = 700 ]"
check "secret 600" "[ \"\$(file_mode '$tmp/app/data/secret_key')\" = 600 ]"

# molnheim_install_nginx: first run installs main + snippet, keeps backup; re-run keeps main
etc="$tmp/etc/nginx"; mkdir -p "$etc"
echo "ORIGINAL" > "$etc/nginx.conf"
echo "MAINTPL" > "$tmp/main_tpl"; echo "SNIPPET" > "$tmp/snippet"
molnheim_install_nginx "$tmp/main_tpl" "$tmp/snippet" "$etc"
check "main replaced on first run" "[ \"\$(cat '$etc/nginx.conf')\" = MAINTPL ]"
check "original backed up" "[ \"\$(cat '$etc/nginx.conf.wvc-orig')\" = ORIGINAL ]"
check "snippet installed" "[ \"\$(cat '$etc/conf.d/webvirtcloud.conf')\" = SNIPPET ]"
echo "HANDEDITED" > "$etc/nginx.conf"
echo "SNIPPET2" > "$tmp/snippet"
molnheim_install_nginx "$tmp/main_tpl" "$tmp/snippet" "$etc"
check "main NOT replaced on re-run" "[ \"\$(cat '$etc/nginx.conf')\" = HANDEDITED ]"
check "snippet refreshed on re-run" "[ \"\$(cat '$etc/conf.d/webvirtcloud.conf')\" = SNIPPET2 ]"

# fresh host: no existing main nginx.conf must not error
etc2="$tmp/etc2/nginx"; mkdir -p "$etc2"
molnheim_install_nginx "$tmp/main_tpl" "$tmp/snippet" "$etc2"
check "fresh host installs main" "[ \"\$(cat '$etc2/nginx.conf')\" = MAINTPL ]"

# fresh host (no original config): a second run must NOT clobber operator edits
etc3="$tmp/etc3/nginx"; mkdir -p "$etc3"
molnheim_install_nginx "$tmp/main_tpl" "$tmp/snippet" "$etc3"
echo "OP_EDIT" > "$etc3/nginx.conf"
molnheim_install_nginx "$tmp/main_tpl" "$tmp/snippet" "$etc3"
check "no-orig second run keeps operator edit" "[ \"\$(cat '$etc3/nginx.conf')\" = OP_EDIT ]"

# molnheim_allowed_hosts: fqdn + loopbacks + IPs, IPv6 bracketed, no duplicates
check "allowed hosts list" "[ \"\$(molnheim_allowed_hosts molnheim.example.com 192.0.2.10 2001:db8::1 127.0.0.1)\" = \"['molnheim.example.com', 'localhost', '127.0.0.1', '[::1]', '192.0.2.10', '[2001:db8::1]']\" ]"
check "allowed hosts without ips" "[ \"\$(molnheim_allowed_hosts molnheim.example.com)\" = \"['molnheim.example.com', 'localhost', '127.0.0.1', '[::1]']\" ]"

[ "$fail" = 0 ] && echo "ALL PASS" || echo "FAILURES"
exit "$fail"
