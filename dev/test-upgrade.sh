#!/usr/bin/env bash
# Test the old installation layout in its own project, away from the real .env.
set -euo pipefail
tmp=$(mktemp -d)
project=molnheimupgrade$(basename "$tmp" | tr -dc 'a-z0-9')
cp compose.image.yml docker-compose.yml "$tmp/"
cd "$tmp"
export MOLNHEIM_CONTAINER="$project" MOLNHEIM_IMAGE="${2:-molnheim:ci}" MOLNHEIM_PULL_POLICY=never
export MOLNHEIM_BIND=127.0.0.1:
unset COMPOSE_FILE
export MOLNHEIM_DATA_VOLUME="${project}_custom-db" MOLNHEIM_CONFIG_VOLUME="${project}_custom-config"
compose() { docker compose -p "$project" -f docker-compose.yml "$@"; }
cleanup() {
    if [ "$?" -ne 0 ]; then compose logs --tail 20 || true; fi
    docker rm -fv "$project-old" >/dev/null 2>&1 || true
    compose down -v
    cd /
    rm -rf "$tmp"
}
trap cleanup EXIT
docker run --name "$project-old" -d "${1:?previous image required}"
for i in {1..90}; do
    if docker exec "$project-old" healthcheck >/dev/null 2>&1; then break; fi
    sleep 2
done
docker exec "$project-old" healthcheck
docker exec "$project-old" sh -ec 'touch backups/marker /var/www/.ssh/marker /var/www/.pki/marker'
panel() { docker exec "$project-old" "$@"; }
fingerprint() {
    panel sha256sum "$1/secret_key" "$1/node_id" | cut -d " " -f1
    panel venv/bin/python -c 'import sqlite3,hashlib; rows=sqlite3.connect("data/db.sqlite3").execute("select username,password from auth_user order by id").fetchall(); assert rows; print(hashlib.sha256(repr(rows).encode()).hexdigest())'
}
before=$(fingerprint data)
docker stop -t 95 "$project-old"
compose create --no-build
copy_old() {
    docker cp -L "$project-old:$1" transfer
    compose cp transfer "molnheim:/srv/molnheim/$2"
    rm -rf transfer
}
copy_old /srv/molnheim/data/db.sqlite3 data/db.sqlite3
for file in secret_key node_id setup_token; do
    copy_old "/srv/molnheim/data/$file" "config/$file"
done
copy_old /var/www/.ssh config/ssh
copy_old /var/www/.pki config/pki
copy_old /srv/molnheim/backups/marker backups/marker
panel() { compose exec -T molnheim "$@"; }
verify() {
    panel sh -ec 'test -f backups/marker; test -f config/ssh/marker; test -f config/pki/marker; test -s config/setup_token'
    test "$before" = "$(fingerprint config)"
}
compose up --no-build -d --wait --wait-timeout 180
verify
compose down
docker compose -p "$project" -f compose.image.yml up -d --wait --wait-timeout 180
verify
