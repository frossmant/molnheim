#!/usr/bin/env bash
# Test the old installation layout in its own project, away from the real .env.
set -euo pipefail
tmp=$(mktemp -d)
project=molnheimupgrade$(basename "$tmp" | tr -dc 'a-z0-9')
cp compose.image.yml docker-compose.legacy.yml "$tmp/"
cp docker-compose.yml "$tmp/compose.yaml"
cd "$tmp"
export MOLNHEIM_CONTAINER="$project" MOLNHEIM_IMAGE="${2:-molnheim:ci}" MOLNHEIM_PULL_POLICY=never
export MOLNHEIM_BIND=127.0.0.1:
unset COMPOSE_FILE
compose() { docker compose -p "$project" -f compose.yaml "$@"; }
cleanup() {
    compose down -v
    rm -f compose.yaml old.yaml compose.image.yml docker-compose.legacy.yml
    cd /
    rmdir "$tmp"
}
trap cleanup EXIT
sed 's|/srv/molnheim/|/srv/webvirtcloud/|g' compose.yaml > old.yaml
MOLNHEIM_IMAGE="${1:?previous image required}" docker compose -p "$project" -f old.yaml up --no-build -d --wait --wait-timeout 180
panel() { compose exec -T molnheim "$@"; }
panel sh -ec 'touch backups/marker /var/www/.ssh/marker /var/www/.pki/marker; test -s data/db.sqlite3'
fingerprint() {
    panel sha256sum data/secret_key data/node_id
    panel venv/bin/python -c 'import sqlite3,hashlib; rows=sqlite3.connect("data/db.sqlite3").execute("select username,password from auth_user order by id").fetchall(); assert rows; print(hashlib.sha256(repr(rows).encode()).hexdigest())'
}
before=$(fingerprint)
compose up --no-build -d --wait --wait-timeout 180
panel sh -ec 'test -f backups/marker; test -f /var/www/.ssh/marker; test -f /var/www/.pki/marker'
after=$(fingerprint)
test "$before" = "$after"
# The registry-only deployment can also attach the same four legacy volumes.
compose down
docker compose -p "$project" -f compose.image.yml -f docker-compose.legacy.yml up -d --wait --wait-timeout 180
panel sh -ec 'test -f backups/marker; test -f /var/www/.ssh/marker; test -f /var/www/.pki/marker'
after=$(fingerprint)
test "$before" = "$after"
