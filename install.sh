#!/usr/bin/env bash
# Modified for Molnheim.
set -euo pipefail
cd "$(dirname "$0")"
case "${1:-}" in
    ""|--docker) exec bash conf/docker/install.sh ;;
    -h|--help) echo "Usage: ./install.sh [--docker]" ;;
    *) echo "Usage: ./install.sh [--docker]" >&2; exit 2 ;;
esac
