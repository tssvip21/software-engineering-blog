#!/bin/bash
set -euo pipefail
umask 077
source "$(dirname "$0")/backup-common.sh"
install -d -m 0700 "$backup_dir"
# An exclusive filename prevents overlapping timer/manual runs from sharing a file.
partial=$(mktemp "$backup_dir/$project-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX.dump.partial")
backup="${partial%.partial}"
cleanup() { rm -f "$partial" "$backup.sha256.partial"; }
trap cleanup EXIT
"${compose[@]}" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$partial"
test -s "$partial"
# Relative names keep checksums valid when the pair is copied to a recovery host.
checksum=$(sha256sum "$partial")
printf '%s  %s\n' "${checksum%% *}" "$(basename "$backup")" > "$backup.sha256.partial"
mv "$partial" "$backup"
mv "$backup.sha256.partial" "$backup.sha256"
printf 'Backup saved: %s\n' "$backup"
