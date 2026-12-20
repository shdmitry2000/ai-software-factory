#!/usr/bin/env bash
# Stage V1: the engine becomes Archon 0.20.x + the archon-software-factory pack.
# Runs on factory-1 as root (sudo -i bash install-pack-on-vm.sh). Idempotent.
#   ARCHON_VERSION   release tag of github.com/coleam00/Archon   (default v0.20.2)
#   PACK_REF         tag of dynamous-community/archon-software-factory (default v0.20.2)
# What it does:
#   1. stops the old engine's web console (archon-console.service, Archon 1cfb8fc5 from source);
#      the old engine has no timers here, and its files stay where they are
#   2. keeps the old ~/.archon as ~/.archon-1cfb8fc5 (once) and starts a fresh home
#   3. installs the release binary to /usr/local/bin/archon, checksum verified
#   4. Claude provider (default), the GitHub forge plugin and the pack, at pinned versions
#   5. archon serve as a service on 127.0.0.1:3090 (same port the console tunnel forwards)
#   6. archon doctor, archon forge check
# Claude Code and gh use root's logins pushed by bin/gcp/push-logins.sh.
set -euo pipefail
ARCHON_VERSION=${ARCHON_VERSION:-v0.20.2}
PACK_REF=${PACK_REF:-v0.20.2}
say() { printf '\n==> %s\n' "$*"; }

say "old engine: stop its web console"
if systemctl list-unit-files archon-console.service >/dev/null 2>&1; then
  systemctl disable --now archon-console.service 2>/dev/null || true
fi
if [ -d /root/.archon ] && [ ! -e /root/.archon/.factory-v ] && [ ! -e /root/.archon-1cfb8fc5 ]; then
  mv /root/.archon /root/.archon-1cfb8fc5
  echo "old Archon home kept at /root/.archon-1cfb8fc5"
fi
mkdir -p /root/.archon && touch /root/.archon/.factory-v

say "Archon $ARCHON_VERSION"
have=$(/usr/local/bin/archon --version 2>/dev/null || true); have=$(printf "%s" "$have" | grep -oE "v?[0-9]+\.[0-9]+\.[0-9]+" | head -1 || true)
if [ "v${have#v}" != "$ARCHON_VERSION" ]; then
  tmp=$(mktemp -d)
  base=https://github.com/coleam00/Archon/releases/download/$ARCHON_VERSION
  curl -fsSL -o "$tmp/archon-linux-x64" "$base/archon-linux-x64"
  curl -fsSL -o "$tmp/checksums.txt" "$base/checksums.txt"
  want=$(awk '$2 ~ /(^|\/)archon-linux-x64$/ {print $1}' "$tmp/checksums.txt")
  got=$(sha256sum "$tmp/archon-linux-x64" | awk '{print $1}')
  [ -n "$want" ] && [ "$want" = "$got" ] || { echo "checksum mismatch for archon-linux-x64" >&2; exit 1; }
  install -m 755 "$tmp/archon-linux-x64" /usr/local/bin/archon
  rm -rf "$tmp"
fi
v=$(archon --version 2>&1 || true); echo "${v%%$'\n'*}"

say "provider, forge plugin, pack"
archon provider add claude
archon ai default claude
plugins=$(archon plugin list 2>&1 || true)
case $plugins in *forge-github*) ;; *) archon plugin add "coleam00/Archon/plugins/forge-github@$ARCHON_VERSION";; esac
if [[ $plugins == *archon-software-factory* ]]; then
  archon plugin update "dynamous-community/archon-software-factory@$PACK_REF"
else
  archon plugin add "dynamous-community/archon-software-factory@$PACK_REF"
fi
archon plugin list

say "archon serve on 127.0.0.1:3090 (reached through bin/gcp/console.sh)"
archon serve --download-only >/dev/null
cat > /etc/systemd/system/archon-serve.service <<UNIT
[Unit]
Description=Archon $ARCHON_VERSION web console (factory pack)
After=network-online.target
[Service]
Environment=HOME=/root HOST=127.0.0.1
# /root/.factory-env holds the Claude login as an export line (bin/gcp/push-logins.sh)
ExecStart=/bin/bash -c 'set -a; [ -f /root/.factory-env ] && . /root/.factory-env; exec /usr/local/bin/archon serve --port 3090'
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now archon-serve.service
sleep 3; systemctl is-active archon-serve.service

say "checks"
set -a; [ -f /root/.factory-env ] && . /root/.factory-env; set +a
cd /root/file-to-markdown-convertor
archon doctor || echo "DOCTOR FAILED"
# Every forge call the pack's stages make, plus workitem.label.added for label intake.
cat > /root/.archon/forge-check-converter.json <<'JSON'
{
  "repo": { "host": "github.com", "path": "shdmitry2000/file-to-markdown-convertor" },
  "operations": [
    "actor.self", "workitem.view", "workitem.comments", "workitem.comment.upsert", "workitem.create", "workitem.close",
    "workitem.assignee.add", "workitem.label.add", "workitem.label.remove", "workitem.label.added",
    "pr.view", "pr.head", "pr.reviews", "pr.threads", "pr.review.submit", "pr.merge-state", "pr.merge", "pr.close",
    "checks.state", "checks.logs", "checks.commit", "attachment.put"
  ]
}
JSON
archon forge check --data-file /root/.archon/forge-check-converter.json --json || echo "FORGE CHECK FAILED"
