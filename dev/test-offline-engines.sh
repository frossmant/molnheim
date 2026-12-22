#!/usr/bin/env bash
# Disposable Linux CI runners only. The installer uses a fixed container name.
set -euo pipefail
[[ ${CI:-} == true && $EUID == 0 ]] || exit 2
for engine in docker podman; do
    "$engine" info >/dev/null
    if "$engine" container inspect molnheim >/dev/null 2>&1; then exit 1; fi
done
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Distinct image IDs, same schema. The separate upgrade job covers older schemas.
printf 'FROM molnheim:ci\nLABEL offline=first\n' | docker build -t molnheim:first -
for tag in first ci; do
    docker save -o "$work/molnheim-$tag.tar" "molnheim:$tag"
done
for engine in docker podman; do
    dest="$work/$engine"
    for tag in first ci; do
        sh deploy/offline/install.sh -d "$dest" -i "$work/molnheim-$tag.tar" >/dev/null
        MOLNHEIM_ENGINE="$engine" sh "$dest/update.sh"
        "$engine" exec molnheim molnheim doctor
        "$engine" exec molnheim test -s data/db.sqlite3
        if [[ $tag == first ]]; then
            before=$(sha256sum "$dest/config/secret_key")
        else
            [[ $(sha256sum "$dest/config/secret_key") == "$before" ]]
            compgen -G "$dest/backups/data-*.tar.gz" >/dev/null
            "$engine" inspect -f '{{.Config.Image}}' molnheim | grep -Eq '(^|/)molnheim:ci$'
        fi
    done
    "$engine" stop -t 95 molnheim
    "$engine" rm molnheim
done
