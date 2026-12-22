#!/usr/bin/env bash
# Modified for Molnheim.
set -euo pipefail
cd "$(dirname "$0")"
case "${1:-}" in
    "") exec bash conf/docker/install.sh ;;
    -h|--help) echo "Usage: ./install.sh" ;;
    *) echo "Usage: ./install.sh" >&2; exit 2 ;;
esac
