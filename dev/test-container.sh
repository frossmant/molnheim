#!/usr/bin/env bash
# Use a unique project and a private copy of Compose, never a developer's .env.
set -euo pipefail
tmp=$(mktemp -d)
project=molnheimtest$(basename "$tmp" | tr -dc 'a-z0-9')
cp compose.image.yml "$tmp/compose.yaml"
cd "$tmp"
export MOLNHEIM_CONTAINER="$project" MOLNHEIM_IMAGE="${1:-molnheim:ci}" MOLNHEIM_PULL_POLICY=never
export MOLNHEIM_BIND=127.0.0.1:
unset COMPOSE_FILE
compose() { docker compose -p "$project" -f compose.yaml "$@"; }
cleanup() {
    compose down -v
    rm -rf "$tmp/recovery"
    rm -f compose.yaml
    cd /
    rmdir "$tmp"
}
trap cleanup EXIT
compose up -d --wait --wait-timeout 180
panel() { compose exec -T molnheim "$@"; }
panel test -s config/setup_token
panel test -s config/secret_key
url="http://$(compose port molnheim 80)"
curl -fsSL "$url/" | grep 'id="setup-form"' >/dev/null
if [[ ${BROWSER_TEST:-} == 1 ]]; then
    panel cat config/setup_token | python3 "$OLDPWD/dev/browser_setup.py" "$url"
    panel test ! -e config/setup_token
fi
panel sh -c 'echo upgrade-check > data/upgrade-check'
compose up -d --force-recreate --wait --wait-timeout 180
panel grep -qx upgrade-check data/upgrade-check
panel molnheim doctor
panel molnheim version | grep -q 'Molnheim 0.1'
panel molnheim status
panel molnheim hosts list
panel molnheim maintenance
panel grep -q 'molnheim maintenance' /etc/cron.d/molnheim-maintenance
backup=$(panel molnheim backup)
panel molnheim verify "$backup"
panel molnheim backup list | grep -Fx "$backup"
panel molnheim backup verify
panel molnheim backup verify "$backup"
panel venv/bin/python - <<'PY'
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

backup, = Path("backups").glob("*-backup-*/db.sqlite3")
assert (backup.parent / "secret_key").read_text().strip() == Path("config/secret_key").read_text().strip()
with TemporaryDirectory() as folder:
    restored = sqlite3.connect(folder + "/restored.db")
    sqlite3.connect(backup.resolve().as_uri() + "?mode=ro", uri=True).backup(restored)
    assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    restored.execute("ATTACH DATABASE 'file:data/db.sqlite3?mode=ro' AS live")
    for table in ("auth_user", "django_migrations"):
        sql = f"SELECT * FROM {{}}.{table} ORDER BY id"
        rows = restored.execute(sql.format("main")).fetchall()
        assert rows and rows == restored.execute(sql.format("live")).fetchall()
PY

# Restore into a new set of volumes after the wizard has created an active user.
if [[ ${BROWSER_TEST:-} == 1 ]]; then
    compose cp "molnheim:$backup" recovery
    before=$(panel sha256sum config/secret_key config/node_id)
    compose down -v
    compose create --no-build
    compose cp recovery/db.sqlite3 molnheim:/srv/molnheim/data/
    for file in secret_key node_id setup.json local_settings.py; do
        if test -f "recovery/$file"; then
            compose cp "recovery/$file" molnheim:/srv/molnheim/config/
        fi
    done
    for dir in ssh pki tls ca; do
        if test -d "recovery/$dir"; then
            compose cp "recovery/$dir" "molnheim:/srv/molnheim/config/"
        fi
    done
    compose up -d --wait --wait-timeout 180
    after=$(panel sha256sum config/secret_key config/node_id)
    test "$before" = "$after"
    panel test ! -e config/setup_token
    panel venv/bin/python manage.py shell -c 'from django.contrib.auth.models import User; assert User.objects.filter(username="smokeadmin", is_active=True, is_superuser=True).exists()'
fi
