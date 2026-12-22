#!/usr/bin/env bash
# Called by ./install.sh from a checkout. Never source user-provided .env as shell code.
set -euo pipefail
umask 077
command -v docker >/dev/null || { echo "Install Docker Engine and Compose first." >&2; exit 1; }
docker info >/dev/null || { echo "Cannot access Docker Engine." >&2; exit 1; }
docker compose version >/dev/null || { echo "Install the Docker Compose plugin." >&2; exit 1; }

if [[ ! -e .env ]]; then
    if [[ -e docker-compose.override.yml ]] || docker container inspect "${MOLNHEIM_CONTAINER:-molnheim}" >/dev/null 2>&1; then
        echo "Existing deployment detected. Preserving its configuration."
    else
        read -r -p "Panel DNS name or IPv4 address [localhost]: " host
        host=${host:-localhost}
        [[ $host =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || { echo "Enter a hostname without a port or scheme." >&2; exit 1; }
        read -r -p "HTTP port [8080]: " port
        port=${port:-8080}
        [[ $port =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || { echo "Invalid port." >&2; exit 1; }
        listen=127.0.0.1
        if [[ $host != localhost && $host != 127.0.0.1 ]]; then
            read -r -p "Listen on all interfaces? Use HTTPS through a proxy on untrusted networks. [y/N]: " public
            [[ $public == [yY] ]] && listen=0.0.0.0
        fi
        read -r -p "Store data in dedicated folders here instead of Docker volumes? [y/N]: " bind
        (set -C
         sed -e "s/^MOLNHEIM_PORT=.*/MOLNHEIM_PORT=$port/" \
             -e "s/^MOLNHEIM_LISTEN=.*/MOLNHEIM_LISTEN=$listen/" \
             -e "s/^MOLNHEIM_HOSTNAME=.*/MOLNHEIM_HOSTNAME=$host/" .env.example > .env)
        if [[ $bind == [yY] ]]; then
            sed -i.bak 's/^# \(MOLNHEIM_[A-Z]*_DIR=\.\/storage\/.*\)$/\1/' .env
            rm -f .env.bak
        fi
    fi
else
    echo "Keeping existing .env settings."
fi

MOLNHEIM_REVISION=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)
export MOLNHEIM_REVISION
docker compose config --quiet
docker compose up -d --wait --wait-timeout 180
echo "Molnheim is healthy. HTTP endpoint:"
docker compose port molnheim 80
if docker compose exec -T molnheim test -s config/setup_token; then
    if [[ -t 1 ]]; then
        echo "One-time setup token:"
        docker compose exec -T molnheim cat config/setup_token
    else
        echo "Retrieve the setup token with: docker compose exec molnheim cat config/setup_token"
    fi
fi
