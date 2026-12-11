#!/bin/bash
set -euo pipefail
umask 077
root=$1 release=$2 entry=$3 slug=$4
case "$slug" in default) identity=wintermute;; flatline) identity=flatline;; *) exit 1;; esac
mount --make-rprivate /
mount -t tmpfs -o size=8m,mode=0700 tmpfs "$root"
cd "$root"
mkdir -p usr/{lib,bin} python core deps runner etc dev empty home/room/.hermes/profiles work tmp
ln -s usr/lib lib
bind_ro() {
    mount --bind "$1" "$2"
    mount -o remount,bind,ro,nosuid,nodev "$2"
}
bind_ro /usr/lib usr/lib
for pair in python:python core:core deps:deps; do
    bind_ro "$release/${pair#*:}" "${pair%%:*}"
done
for pair in /usr/bin/setpriv:usr/bin/setpriv /usr/bin/env:usr/bin/env "$entry/native_worker.py:runner/native_worker.py"; do
    : >"${pair#*:}"
    bind_ro "${pair%%:*}" "${pair#*:}"
done
: >dev/null
mount --bind /dev/null dev/null
printf '127.0.0.1 localhost\n' >etc/hosts
printf 'root:x:0:0:room:/home/room:/bin/false\n' >etc/passwd
profile=home/room/.hermes
if [[ "$slug" == flatline ]]; then profile+=/profiles/flatline; fi
mkdir -p "$profile"/{cron,sessions,logs/curator,memories,pairing,hooks,image_cache,audio_cache,skills}
install -m 0400 "$entry/room-profiles/$identity.txt" "$profile/SOUL.md"
printf '%s\n' 'model: {context_length: 2048}' 'compression: {enabled: false}' 'skills: {disabled: true}' 'plugins: {enabled: []}' 'mcp_servers: {}' >"$profile/config.yaml"
mount --rbind "$root" "$root"
mount -o remount,bind,ro,nosuid,nodev "$root"
exec chroot "$root" /usr/bin/setpriv --no-new-privs --bounding-set=-all -- /usr/bin/env -i HOME=/home/room HERMES_HOME=/home/room/.hermes PATH=/empty LANG=C.UTF-8 HERMES_BUNDLED_PLUGINS=/empty /python/bin/python3 -IBS /runner/native_worker.py "$slug"
