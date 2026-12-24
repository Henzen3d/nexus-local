#!/usr/bin/env bash
# Sem --apply, apenas verifica o layout ativo.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
exec 9<.
flock -n 9 || { echo "Já existe um deploy neste checkout." >&2; exit 1; }
exec .venv/bin/python -I scripts/deploy.py "$@"
