#!/bin/sh
# Modified for Molnheim.
set -eu
root=$(pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/kit"
cp deploy/offline/*.sh deploy/offline/.env.example deploy/offline/docker-compose.yml "$tmp/kit/"
cd "$tmp/kit"
sh -n install.sh
sh -n update.sh
# Run the updater probe against stopped SQLite snapshots without a Docker daemon.
python3 - <<'PY'
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

source = Path("update.sh").read_text().split('python "$old" -c '+chr(39), 1)[1].split(chr(39), 1)[0]
snapshot = Path("check")
snapshot.mkdir()
probe = source.replace("/check/db.sqlite3", "check/db.sqlite3")

def check(valid=True):
    before = {p: p.read_bytes() for p in snapshot.iterdir()}
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert before == {p: p.read_bytes() for p in snapshot.iterdir()}
    if valid:
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)[0]
    assert result.returncode and not result.stdout and "Traceback" not in result.stderr

check(False)
db = sqlite3.connect("source.db")
assert db.execute("pragma journal_mode=wal").fetchone()[0] == "wal"
db.execute("create table django_migrations(app text, name text)")
db.execute("pragma wal_checkpoint(truncate)")
db.execute("insert into django_migrations values (?, ?)", ("computes", "0018_cluster"))
db.commit()
target = snapshot / "db.sqlite3"
shutil.copyfile("source.db", target)
assert check() == []
wal = snapshot / "db.sqlite3-wal"
shutil.copyfile("source.db-wal", wal)
db.close()
assert check() == [["computes", "0018_cluster"]]
wal.unlink()
target.write_bytes(b"invalid database")
check(False)
PY
mkdir images bin
export PATH="$PWD/bin:$PATH"
echo 'echo panel.test' > bin/hostname
echo 'echo "2: eth0 inet 192.0.2.18/24"; echo "3: docker0 inet 172.17.0.1/16"' > bin/ip
echo 'touch "$0.called"; exit 1' > bin/docker
chmod +x bin/*
echo image > images/molnheim-master-123.tar.gz
sh install.sh -d ../panel > ../first
test ! -f bin/docker.called
grep -q 'Initial admin password:' ../first
grep -q 'https://192.0.2.18:8443' ../panel/.env
grep -q 'panel.test' ../panel/.env
if grep -q 172.17 ../panel/.env; then exit 1; fi
test "$(ls -l ../panel/.env | cut -c1-10)" = -rw-------
echo 'EXTRA=unchanged' >> ../panel/.env
cp ../panel/.env ../before
echo next > images/molnheim-next.tar
echo 'MOLNHEIM_FUTURE=option' >> .env.example
sh install.sh -d ../panel -i images/molnheim-next.tar > ../second
if grep -q 'password:' ../second; then exit 1; fi
grep -q MOLNHEIM_FUTURE ../second
cmp ../before ../panel/.env.previous
sed 's/molnheim:master-123/molnheim:next/' ../before | cmp - ../panel/.env
test ! -e ../panel/images/molnheim-master-123.tar.gz
if sh "$root/deploy/offline/update.sh" 2>/dev/null; then exit 1; fi
echo portable > custom.tar
sh install.sh -d ../custom -i custom.tar >/dev/null
grep -qx MOLNHEIM_IMAGE=molnheim:latest ../custom/.env
# A Docker host loading a Podman archive needs both local tags.
cat > bin/docker <<'STUB'
#!/bin/sh
echo "$*" >> "$PWD/commands"
case "$1" in
    load) echo "Loaded image: localhost/molnheim:next" ;;
    container) exit 1 ;;
    image) echo sha256:local ;;
esac
STUB
(cd ../panel && MOLNHEIM_ENGINE=docker sh update.sh > /dev/null)
echo db > ../panel/data/db.sqlite3
echo key > ../panel/config/secret_key
(cd ../panel && MOLNHEIM_ENGINE=docker sh update.sh >/dev/null)
tar -tzf ../panel/backups/data-*.tar.gz | grep -qx './secret_key'
tar -tzf ../panel/backups/data-*.tar.gz | grep -qx './db.sqlite3'
grep -qx 'tag localhost/molnheim:next molnheim:next' ../panel/commands
grep -qx 'tag localhost/molnheim:next molnheim:latest' ../panel/commands
grep -q 'up -d --force-recreate' ../panel/commands
if grep -qw pull ../panel/commands; then exit 1; fi
# A failed update may retry only with an unchanged SQLite schema.
cat > bin/docker <<'STUB'
#!/bin/sh
case "$1" in
    load) echo "Loaded image: molnheim:next" ;;
    inspect)
        case "$*" in
            *"/srv/molnheim/data"*) echo "$(pwd -P)/data" ;;
            *"/srv/molnheim/config"*) echo "$(pwd -P)/config" ;;
            *) echo old-image ;;
        esac ;;
    run)
        if [ -f changed ] && [ -f attempt ]; then echo different; else echo schema; fi ;;
    compose)
        case "$*" in
            *"up -d"*)
                if [ "$MOLNHEIM_IMAGE" = molnheim:previous ]; then
                    test "$MOLNHEIM_ENV_FILE" = .env.healthy || exit 1
                    test "$MOLNHEIM_LOGS_DIR" = "$(pwd -P)/original-logs" || exit 1
                    test "$MOLNHEIM_BACKUP_DIR" = "$(pwd -P)/original-backups" || exit 1
                    touch recovered
                else
                    touch attempt
                    exit 1
                fi ;;
        esac ;;
esac
STUB
(cd ../panel
    sed -e 's|^MOLNHEIM_LOGS_DIR=.*|MOLNHEIM_LOGS_DIR=./original-logs|' \
        -e 's|^MOLNHEIM_BACKUP_DIR=.*|MOLNHEIM_BACKUP_DIR=./original-backups|' .env > .env.healthy
    mkdir original
    mv backups/*.tar.gz original/
    if MOLNHEIM_ENGINE=docker sh update.sh > /dev/null 2> error; then exit 1; fi
    grep -q 'Previous image is healthy again' error
    test -f recovered
    rm recovered attempt
    mkdir second
    mv backups/*.tar.gz second/
    touch changed
    if MOLNHEIM_ENGINE=docker sh update.sh >/dev/null 2> error; then exit 1; fi
    grep -q 'Cannot verify database compatibility' error
    test ! -f recovered
)
