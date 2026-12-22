#!/bin/sh
# Modified for Molnheim. The test image adds a syscall tracer, never shipped.
set -eu
engine=${1:-docker}
case "$engine" in docker|podman) ;; *) exit 2 ;; esac
sh dev/check-image-inputs.sh
sh dev/test-offline-install.sh
name=molnheim-offcheck-$$
cleanup() {
    "$engine" rm -fv "$name" >/dev/null 2>&1 || :
    "$engine" image rm "$name:trace" "$name:base" >/dev/null 2>&1 || :
}
trap cleanup EXIT
if [ "$engine" = podman ]; then export BUILDAH_FORMAT=docker; fi
"$engine" build -t "$name:base" .
"$engine" build -t "$name:trace" -f - . <<BUILD
FROM $name:base
RUN apt-get update -qq && apt-get install -y --no-install-recommends strace
BUILD
"$engine" run -d --network none --hostname localhost --name "$name" -e MOLNHEIM_TLS=1 -e MOLNHEIM_HTTPS=1 \
    -e MOLNHEIM_ADMIN_PASSWORD="$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')" \
    --entrypoint strace "$name:trace" -f -e trace=connect,sendto,sendmsg -o /tmp/network.log \
    start supervisord -c /etc/supervisor/supervisord.conf
ready() {
    i=0
    until "$engine" exec "$name" healthcheck >/dev/null 2>&1; do
        i=$((i + 1))
        if [ "$i" -gt 75 ]; then "$engine" logs "$name"; exit 1; fi
        sleep 2
    done
}
ready
"$engine" exec -i "$name" venv/bin/python - < dev/offline-pages.py
if "$engine" exec "$name" venv/bin/python manage.py restore /nonexistent 2>&1 | grep -q 'Stop Gunicorn'; then
    echo "Live restore refused"
else
    exit 1
fi
"$engine" exec "$name" sh -ec '
    test -s config/ssh/id_ed25519
    test -d backups && test -d config/pki
    test -s /tmp/network.log
    if grep "sa_family=AF_INET" /tmp/network.log | grep -Ev "127[.]0[.]0[.]1|::1"; then exit 1; fi
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj /CN=operator \
        -keyout config/tls/molnheim.key -out config/tls/molnheim.crt
    sha256sum config/tls/molnheim.* > /tmp/operator.sha
    cp config/tls/molnheim.crt config/ca/operator.crt
    rm config/ssh/config
'
"$engine" restart -t 5 "$name" >/dev/null
ready
"$engine" exec "$name" sh -ec 'sha256sum -c /tmp/operator.sha; openssl verify config/tls/molnheim.crt; test -s config/ssh/config'
