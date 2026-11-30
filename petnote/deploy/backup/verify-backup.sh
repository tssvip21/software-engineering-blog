#!/bin/bash
set -euo pipefail
umask 077
source "$(dirname "$0")/backup-common.sh"
# Select only a complete published pair, never an in-progress dump.
backup=""
while IFS= read -r candidate; do
    if [ -f "$candidate.sha256" ]; then backup="$candidate"; fi
done < <(find "$backup_dir" -maxdepth 1 -type f -name "$project-*.dump" | sort)
test -n "$backup"
(cd "$backup_dir" && sha256sum -c "$(basename "$backup").sha256")
check_db="restore_check_$(date -u +%Y%m%d%H%M%S)_$$"
db_user=$("${compose[@]}" exec -T db printenv POSTGRES_USER)
"${compose[@]}" exec -T db createdb -U "$db_user" "$check_db"
cleanup() { "${compose[@]}" exec -T db dropdb -U "$db_user" --if-exists "$check_db"; }
trap cleanup EXIT
"${compose[@]}" exec -T db pg_restore -U "$db_user" -d "$check_db" --exit-on-error < "$backup"
"${compose[@]}" exec -T db psql -U "$db_user" -d "$check_db" -v ON_ERROR_STOP=1 -c 'SELECT COUNT(*) AS restored_migrations FROM django_migrations; SELECT COUNT(*) AS restored_references FROM care_reference;'
printf 'Backup restored and checked in an isolated database.\n'
