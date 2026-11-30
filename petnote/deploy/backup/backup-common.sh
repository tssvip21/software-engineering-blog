#!/bin/bash
# Shared paths; explicit overrides support separate backup/restore environments.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
project_dir=$(dirname "$PWD")
project="${PETNOTE_COMPOSE_PROJECT:-$(basename "$project_dir")}"
env_file="${PETNOTE_ENV_FILE:-$project_dir/production.env}"
backup_dir="${PETNOTE_BACKUP_DIR:-/var/backups/$project}"
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { printf 'Invalid Compose project name.\n' >&2; exit 1; }
[[ "$backup_dir" = /* ]] || { printf 'Backup directory must be absolute.\n' >&2; exit 1; }
test -f "$env_file"
compose=(docker compose -f compose.production.yaml --env-file "$env_file" -p "$project")
