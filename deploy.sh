#!/usr/bin/env bash
# Deploy this checkout: copy, check, restart, verify; put the old code back on failure.
#
#   ./deploy.sh <ssh-host> <app-dir> <owner> [unit ...]
#
# Every tracked top-level *.py goes along (devstub.py is dev only), so a new
# module cannot be forgotten: main.py fails at import without it. Without units
# (a standby whose service must stay down) nothing is restarted.
# The previous code is kept as <app-dir>/.rollback/<timestamp>.tgz; to go back:
#   tar xzf <that file> -C <app-dir> && systemctl restart <units>
set -euo pipefail
[ $# -ge 3 ] || { sed -n '2,11p' "$0"; exit 2; }
host=$1 app=$2 owner=$3; shift 3
cd "$(dirname "$0")"
stamp=$(date +%Y%m%d-%H%M%S)

files=$(git ls-files -- ':(glob)*.py' ':(exclude)devstub.py' requirements.txt test-web.sh web tests clients)
stage=$(ssh "$host" mktemp -d /tmp/memweb.XXXXXX)
# shellcheck disable=SC2086
COPYFILE_DISABLE=1 tar --no-xattrs -czf - $files | ssh "$host" "tar xzf - -C $stage"

ssh "$host" bash -s -- "$app" "$owner" "$stage" "$stamp" "$@" <<'REMOTE'
set -euo pipefail
app=$1 owner=$2 stage=$3 stamp=$4; shift 4
cd "$app"
mkdir -p .rollback && chmod 700 .rollback
tar czf ".rollback/$stamp.tgz" *.py requirements.txt test-web.sh web tests clients
# Import the new code with an empty store before the live files are touched.
probe=$(mktemp -d)
(cd "$stage" && env -i PATH="$PATH" CLAUDE_MEMORY_TOKEN=probe MEMORY_ENV_FILE="$probe/none" \
    MEMORY_DATA_DIR="$probe" MEMORY_FLAG_DIR="$probe" PYTHONDONTWRITEBYTECODE=1 \
    "$app/venv/bin/python" -c 'import main')
rm -rf "$probe"
chown -R "$owner" "$stage"
cp -a "$stage"/* "$app/"     # not "$stage/.": that would copy the 0700 mode of the stage
rm -rf "$stage"
[ $# -gt 0 ] || { echo "copied; no unit restarted"; exit 0; }
systemctl restart "$@"
sleep 6
if systemctl is-active "$@"; then
    echo "deployed $stamp"
else
    echo "FAILED: restoring .rollback/$stamp.tgz" >&2
    tar xzf ".rollback/$stamp.tgz" -C "$app"
    systemctl restart "$@"
    exit 1
fi
REMOTE
