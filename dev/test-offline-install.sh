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
grep -q 'up -d --remove-orphans' ../panel/commands
if grep -qw pull ../panel/commands; then exit 1; fi
