#!/bin/sh
# Modified for Molnheim. Run from a dedicated offline installation.
set -eu
umask 077
cd "$(dirname "$0")"
fail() { echo "$*" >&2; exit 1; }
[ -f .env ] || fail "Run sh install.sh -d DIR from the bundle first."
envfile=.env
setting() {
    awk -v key="$1" -v fallback="$2" 'index($0,key"=")==1 {v=substr($0,length(key)+2);n++}
        END{if(n>1) exit 1; print length(v)?v:fallback}' "$envfile"
}
engine=${MOLNHEIM_ENGINE:-$(setting MOLNHEIM_ENGINE auto)}
if [ "$engine" = auto ]; then
    if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then engine=docker; else engine=podman; fi
fi
case "$engine" in docker|podman) ;; *) fail "Choose docker or podman" ;; esac
"$engine" info >/dev/null || fail "Cannot use $engine"
image=$(setting MOLNHEIM_IMAGE molnheim:latest)
config=$(setting MOLNHEIM_CONFIG_DIR ./config)
logs=$(setting MOLNHEIM_LOGS_DIR ./logs)
data=$(setting MOLNHEIM_DATA_DIR ./data)
backup=$(setting MOLNHEIM_BACKUP_DIR ./backups)
keep=$(setting MOLNHEIM_BACKUP_KEEP 7)
port=$(setting MOLNHEIM_HTTPS_PORT 8443)
case "$port:$keep" in *[!0-9:]*) fail "Invalid port or retention" ;; esac
[ "$port" -ge 1 ] && [ "$port" -le 65535 ] && [ "$keep" -ge 1 ] || fail "Invalid port or retention"
case "$image" in molnheim:*) ;; *) fail "Use a local molnheim:TAG" ;; esac
case "$data$backup$config$logs" in *[:\$]*|*\'*) fail "Use plain directory paths" ;; esac
# Rootless Podman maps the panel uid outside the invoking account.
as_owner() {
    if [ "$engine" = podman ] && [ "$(id -u)" != 0 ]; then
        podman unshare "$@"
    else
        "$@"
    fi
}
directory() {
    [ -n "$1" ] && [ ! -L "$1" ] || fail "Use a dedicated directory"
    mkdir -p "$1"
    as_owner sh -c 'CDPATH= cd "$1" && pwd -P' sh "$1"
}
data=$(directory "$data")
config=$(directory "$config")
logs=$(directory "$logs")
backup=$(directory "$backup")
check_dirs() {
    while [ "$#" -gt 0 ]; do
        dir=$1
        shift
        case "$dir" in /|"$PWD") fail "Use dedicated storage directories" ;; esac
        case "$PWD/" in "$dir/"*) fail "Storage cannot contain the installation" ;; esac
        for other do
            case "$dir/" in "$other/"*) fail "Overlapping storage directories" ;; esac
            case "$other/" in "$dir/"*) fail "Overlapping storage directories" ;; esac
        done
    done
}
check_dirs "$data" "$config" "$logs" "$backup"
archive=$(cat images/current)
case "$archive" in */*|'') fail "Invalid archive" ;; esac
[ -s "images/$archive" ] || fail "Missing image archive"
# Do not replace an unrelated panel, even if it has the same container name.
old=
if "$engine" container inspect molnheim >/dev/null 2>&1; then
    attached=$("$engine" inspect -f '{{range .Mounts}}{{if eq .Destination "/srv/molnheim/data"}}{{.Source}}{{end}}{{end}}' molnheim)
    [ "$attached" = "$data" ] || fail "Existing molnheim uses another data directory"
    attached=$("$engine" inspect -f '{{range .Mounts}}{{if eq .Destination "/srv/molnheim/config"}}{{.Source}}{{end}}{{end}}' molnheim)
    [ "$attached" = "$config" ] || fail "Existing molnheim uses another config directory"
    old=$("$engine" inspect -f '{{.Image}}' molnheim)
fi
loaded=$("$engine" load -i "images/$archive")
printf '%s\n' "$loaded"
source=$(printf '%s\n' "$loaded" | awk '/^Loaded image:/ && $NF ~ /^(localhost\/|docker\.io\/library\/)?molnheim:/ {print $NF; exit}')
[ -n "$source" ] || fail "Expected an archive containing molnheim:TAG"
"$engine" image inspect "$source" >/dev/null
short=${source##*/}
if [ "$source" != "$short" ]; then
    "$engine" tag "$source" "$short"
fi
"$engine" tag "$source" molnheim:latest
if [ "$image" != molnheim:latest ] && [ "$image" != "$short" ]; then
    echo "Using configured $image instead of $source." >&2
fi
"$engine" image inspect "$image" >/dev/null || fail "Configured image not loaded. Check MOLNHEIM_IMAGE."
# Only retry a known healthy deployment with the same SQLite migration history.
schema() {
    "$engine" run --rm --network none --pull=never -v "$data:/check:ro" \
        --entrypoint /srv/molnheim/venv/bin/python "$old" -c '
import json, shutil, sqlite3, sys, tempfile
from pathlib import Path

# The panel is stopped. SQLite may need to rebuild the WAL index, even
# for a read-only check. Never create it in the production data directory.
try:
    with tempfile.TemporaryDirectory() as tmp:
        for suffix in ("", "-wal", "-journal"):
            src = Path("/check/db.sqlite3" + suffix)
            try:
                src.lstat()
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            if src.is_symlink() or not src.is_file():
                raise OSError("Unexpected file type: " + src.name)
            shutil.copyfile(src, Path(tmp) / src.name)
        db = sqlite3.connect("file:" + tmp + "/db.sqlite3?mode=rw", uri=True)
        try:
            if db.execute("pragma quick_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("SQLite quick_check failed")
            result = [db.execute(sql).fetchall() for sql in (
                "select app, name from django_migrations order by app, name",
                "select sql from sqlite_master order by type, name")]
        finally:
            db.close()
    print(json.dumps(result))
except (OSError, sqlite3.Error) as error:
    print("SQLite rollback check failed:", error, file=sys.stderr)
    sys.exit(1)' || return 1
}
before=
compose() {
    MOLNHEIM_ENV_FILE="$envfile" MOLNHEIM_CONFIG_DIR="$config" MOLNHEIM_LOGS_DIR="$logs" MOLNHEIM_BACKUP_DIR="$backup" \
    MOLNHEIM_IMAGE="$image" MOLNHEIM_DATA_DIR="$data" MOLNHEIM_HTTPS_PORT="$port" \
        docker compose --env-file "$envfile" -f docker-compose.yml "$@"
}
mkdir -p "$backup/panel"
if [ "$engine" = docker ]; then compose config --quiet; fi
contents=$(as_owner ls -A "$data"; as_owner ls -A "$config")
if [ -n "$old" ] || [ -n "$contents" ]; then
    usage=$(as_owner du -sk "$data" "$config")
    size=$(printf '%s\n' "$usage" | awk '{sum+=$1} END{print sum}')
    free=$(df -Pk "$backup" | awk 'END{print $4}')
    [ "$free" -gt "$((size + 1024))" ] || fail "Not enough space for backup"
    snapshot=$backup/data-$(date -u +%Y%m%dT%H%M%SZ).tar.gz
    [ ! -e "$snapshot" ] || fail "A snapshot already exists for this second"
    if [ -n "$old" ]; then
        "$engine" tag "$old" molnheim:previous
        "$engine" stop -t 95 molnheim
        if [ -f .env.healthy ] && ! grep -Eq '^MOLNHEIM_(DB_HOST=.+|DATABASE=postgresql)' .env .env.healthy; then
            before=$(schema) || before=
            if [ -z "$before" ]; then
                echo "Warning: automatic rollback unavailable. Continuing with backup and health checks." >&2
            fi
        fi
    fi
    if ! as_owner tar -czf - -C "$data" . -C "$config" . > "$snapshot.part" || ! tar -tvzf "$snapshot.part" > "$snapshot.list" ||
        grep -q '^[^d-]' "$snapshot.list"; then
        rm -f "$snapshot.part" "$snapshot.list"
        if [ -n "$old" ]; then "$engine" start molnheim; fi
        fail "Backup failed"
    fi
    rm -f "$snapshot.list"
    mv "$snapshot.part" "$snapshot"
    echo "Saved $snapshot"
fi
launch() {
    if [ "$engine" = docker ]; then
        compose up -d --force-recreate || return 1
    else
        if "$engine" container inspect molnheim >/dev/null 2>&1; then
            podman rm molnheim || return 1
        fi
        set --
        cpus=$(setting MOLNHEIM_CPUS "") || return 1
        memory=$(setting MOLNHEIM_MEMORY_LIMIT "") || return 1
        pids=$(setting MOLNHEIM_PIDS_LIMIT "") || return 1
        [ -z "$cpus" ] || set -- "$@" "--cpus=$cpus"
        [ -z "$memory" ] || set -- "$@" "--memory=$memory"
        [ -z "$pids" ] || set -- "$@" "--pids-limit=$pids"
        # as in docker-compose.yml: only what its start and its services need
        for capability in AUDIT_WRITE CHOWN DAC_OVERRIDE FOWNER KILL NET_BIND_SERVICE SETGID SETUID; do
            set -- "$@" "--cap-add=$capability"
        done
        podman run "$@" --cap-drop=ALL --security-opt=no-new-privileges --pull=never -d --name molnheim --restart=unless-stopped --stop-timeout 95 \
            --log-driver=k8s-file --log-opt "max-size=$(setting MOLNHEIM_LOG_SIZE_MB 10)m" --env-file "$envfile" \
            -p "$port:443" -v "$data:/srv/molnheim/data:Z" -v "$config:/srv/molnheim/config:Z" \
            -v "$logs:/srv/molnheim/runtime-logs:Z" -v "$backup/panel:/srv/molnheim/backups:Z" "$image" || return 1
    fi
    i=0
    until "$engine" exec molnheim healthcheck >/dev/null 2>&1; do
        i=$((i + 1))
        [ "$i" -lt 90 ] || return 1
        sleep 2
    done
}
if ! launch; then
    echo "Update failed. Backup location: $backup" >&2
    [ -n "$old" ] || fail "First start failed. Check container logs."
    if "$engine" container inspect molnheim >/dev/null 2>&1; then
        "$engine" stop -t 95 molnheim || fail "Cannot stop failed update"
    fi
    [ -n "$before" ] && [ "$before" = "$(schema)" ] || fail "Cannot verify database compatibility. Follow the rollback guide."
    image=molnheim:previous
    envfile=.env.healthy
    # Never point the previous image at unverified data or new log/backup mounts.
    [ "$(directory "$(setting MOLNHEIM_DATA_DIR ./data)")" = "$data" ] &&
        [ "$(directory "$(setting MOLNHEIM_CONFIG_DIR ./config)")" = "$config" ] ||
        fail "Previous storage differs. Follow the rollback guide."
    logs=$(directory "$(setting MOLNHEIM_LOGS_DIR ./logs)")
    backup=$(directory "$(setting MOLNHEIM_BACKUP_DIR ./backups)")
    check_dirs "$data" "$config" "$logs" "$backup"
    mkdir -p "$backup/panel"
    port=$(setting MOLNHEIM_HTTPS_PORT 8443)
    launch || fail "Previous image failed. Follow the rollback guide."
    fail "Previous image is healthy again. Review .env before retrying."
fi
healthy=$(mktemp .env.healthy.XXXXXX)
cp .env "$healthy"
mv "$healthy" .env.healthy
# Only expire this kit's dated archives after a healthy start.
set -- "$backup"/data-????????T??????Z.tar.gz
while [ "$#" -gt "$keep" ]; do rm -f "$1"; shift; done
# Retire only tags recorded by this kit, and only if nobody has retagged them.
history=images/loaded-$engine
current=$("$engine" image inspect -f '{{.Id}}' "$image")
previous=$("$engine" image inspect -f '{{.Id}}' molnheim:previous 2>/dev/null || :)
next=$(mktemp images/.loaded.XXXXXX)
if [ -f "$history" ]; then
    while read -r id tag; do
        case "$tag" in molnheim:latest|molnheim:previous) continue ;; molnheim:*|localhost/molnheim:*|docker.io/library/molnheim:*) ;; *) continue ;; esac
        actual=$("$engine" image inspect -f '{{.Id}}' "$tag" 2>/dev/null || :)
        [ -n "$actual" ] && [ "$actual" = "$id" ] || continue
        if [ "$id" != "$current" ] && [ "$id" != "$previous" ]; then
            "$engine" image rm "$tag" >/dev/null 2>&1 && continue
        fi
        printf '%s %s\n' "$id" "$tag" >> "$next"
    done < "$history"
fi
for tag in "$source" "$short"; do
    id=$("$engine" image inspect -f '{{.Id}}' "$tag")
    printf '%s %s\n' "$id" "$tag" >> "$next"
done
sort -u "$next" > "$history.new"
mv "$history.new" "$history"
rm -f "$next"
echo "Molnheim is healthy. HTTPS port $port."
