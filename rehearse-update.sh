#!/bin/sh
# Modified for Molnheim. Tries an update on a copy of the panel, without a network, while the panel goes on running.
set -eu
umask 077
usage() {
    cat <<'TEXT'
Usage: sh rehearse-update.sh [IMAGE]

Run it where you run docker compose for Molnheim. It copies the database and
settings of the running panel into a container of the new version that has no
network, updates the copy there and opens the panel's pages. The running panel
is only read, and the copy is deleted at the end.

IMAGE    the new version, such as ghcr.io/frossmant/molnheim:0.1.
         Without it, it is built from the source checkout in this folder.

MOLNHEIM_CONTAINER    the name of the running container (default: molnheim)
TEXT
}
case "${1:-}" in -h|--help) usage; exit 0 ;; -*) usage >&2; exit 2 ;; esac
[ "$#" -le 1 ] || { usage >&2; exit 2; }
fail() { echo "The rehearsal failed: $*" >&2; exit 1; }
step() { echo "== $*"; }

# the names .env gives, as Compose reads them
setting() { [ ! -f .env ] || sed -n "s/^$1=//p" .env | tail -n 1 | tr -d "\"'"; }
live=${MOLNHEIM_CONTAINER:-$(setting MOLNHEIM_CONTAINER)}
live=${live:-molnheim}
docker info >/dev/null 2>&1 || fail "Docker does not answer. Run this as root (sudo) or as a user who may use Docker."
[ "$(docker container inspect -f '{{.State.Running}}' "$live" 2>/dev/null || :)" = true ] ||
    fail "no running container is named $live. Name it with MOLNHEIM_CONTAINER=NAME."
if docker container inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$live" | grep -Eq '^MOLNHEIM_(DB_HOST=.|DATABASE=postgresql)'; then
    fail "the panel uses PostgreSQL. Copy the database with pg_dump and try the update in a project of its own."
fi

copy=molnheim-rehearsal
! docker container inspect "$copy" >/dev/null 2>&1 || fail "a container named $copy is there: another rehearsal runs, or was cut short. Remove it with: docker rm -fv $copy"
tmp=$(mktemp -d)
clean() {
    result=$?
    trap - EXIT
    if [ "$result" -ne 0 ] && docker container inspect "$copy" >/dev/null 2>&1; then
        echo "-- The last lines of the new version's log:" >&2
        docker logs --tail 40 "$copy" >&2 2>&1 || :
    fi
    docker rm -fv "$copy" >/dev/null 2>&1 || :
    docker volume rm -f "$copy-config" "$copy-data" "$copy-logs" "$copy-backups" >/dev/null 2>&1 || :
    rm -rf "$tmp"
    [ "$result" -eq 0 ] || echo "The running panel was not changed." >&2
    exit "$result"
}
trap clean EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ "$#" -eq 1 ]; then
    image=$1
    step "The new version: $image"
    docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image" || fail "the image cannot be fetched"
else
    [ -f Dockerfile ] && [ -f manage.py ] || fail "this folder has no source checkout. Name the new image instead."
    image=molnheim:rehearsal
    step "Building the new version from this folder"
    docker build --build-arg "MOLNHEIM_REVISION=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" -t "$image" . || fail "the image cannot be built"
fi

step "Copying the panel's database and settings"
# SQLite's own backup: whole, although the panel goes on writing
docker exec -i -u www-data "$live" venv/bin/python3 - > "$tmp/copy.tar" <<'PY' || fail "the panel's data cannot be copied"
import os, sqlite3, sys, tarfile, tempfile

skipped = {"db.sqlite3", "db.sqlite3-wal", "db.sqlite3-shm", "db.sqlite3-journal"}
with tempfile.TemporaryDirectory() as folder:
    path = os.path.join(folder, "db.sqlite3")
    source, target = sqlite3.connect("file:data/db.sqlite3?mode=ro", uri=True), sqlite3.connect(path)
    source.backup(target)
    target.close()
    source.close()
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        archive.add(path, "data/db.sqlite3")
        for name in sorted(os.listdir("config")):
            if name not in skipped and not name.startswith("before-restore-"):
                archive.add(os.path.join("config", name), "config/" + name)
PY
docker exec -i -u www-data "$live" venv/bin/python3 - > "$tmp/before" <<'PY' || fail "the panel's data cannot be read"
import sqlite3

db = sqlite3.connect("file:data/db.sqlite3?mode=ro", uri=True)
print(*(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in ("computes_compute", "instances_instance", "auth_user")))
PY

# what was set for the running panel, not what its image brought along; and the files it was given besides its four folders
old=$(docker container inspect -f '{{.Image}}' "$live")
docker container inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$live" | sed '/^$/d' > "$tmp/env.live"
docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$old" 2>/dev/null | sed '/^$/d' > "$tmp/env.image" || :
{ grep -vxF -f "$tmp/env.image" "$tmp/env.live" || :; } | grep -v '^MOLNHEIM_TRUSTED_PROXIES=' > "$tmp/env" || :
[ -s "$tmp/env.image" ] || cp "$tmp/env.live" "$tmp/env"
docker container inspect -f '{{range .Mounts}}{{if eq .Type "bind"}}{{println .Source "|" .Destination}}{{end}}{{end}}' "$live" |
    sed -n 's/ | /|/p' | grep -Ev '\|/srv/molnheim/(config|data|runtime-logs|backups)$' > "$tmp/mounts" || :

step "Starting the new version on the copy, without a network"
set --
while IFS='|' read -r from to; do
    [ -z "$from" ] || set -- "$@" -v "$from:$to:ro"
done < "$tmp/mounts"
docker create --name "$copy" --network none --env-file "$tmp/env" --security-opt no-new-privileges:true --cap-drop ALL \
    --cap-add AUDIT_WRITE --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER --cap-add KILL --cap-add NET_BIND_SERVICE --cap-add SETGID --cap-add SETUID \
    -v "$copy-config:/srv/molnheim/config" -v "$copy-data:/srv/molnheim/data" -v "$copy-logs:/srv/molnheim/runtime-logs" -v "$copy-backups:/srv/molnheim/backups" \
    "$@" "$image" >/dev/null || fail "the new version cannot be started"
docker cp - "$copy:/srv/molnheim/" < "$tmp/copy.tar" >/dev/null || fail "the copy cannot be put into the new version"
rm -f "$tmp/copy.tar"
began=$(date +%s)
docker start "$copy" >/dev/null || fail "the new version cannot be started"
until docker exec "$copy" healthcheck >/dev/null 2>&1; do
    [ "$(docker container inspect -f '{{.State.Running}}' "$copy")" = true ] && [ "$(docker container inspect -f '{{.RestartCount}}' "$copy")" = 0 ] || fail "the new version stopped while it started"
    [ "$(($(date +%s) - began))" -lt 900 ] || fail "the new version was not ready after 15 minutes"
    sleep 3
done
echo "Ready after $(($(date +%s) - began)) seconds, the changes to the database included."

step "Opening the panel's pages"
read -r hosts vms users < "$tmp/before"
docker exec -u www-data "$copy" venv/bin/python3 conf/docker/rehearse.py "$hosts" "$vms" "$users" || fail "see above"
echo
echo "The update works on a copy of your panel. Now update it as the upgrade guide says; take a backup first."
