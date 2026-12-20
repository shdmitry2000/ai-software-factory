#!/usr/bin/env bash
# V3: write and register the archon-software-factory pack's bindings for the
# product repo on factory-1, set up label intake and CI waits (one sources
# file), and keep the wake loop running. Runs on the VM as root:
#   sudo -i bash pack-bindings-on-vm.sh [owner/name] [labellers] [host]
# Safe to run again: it rewrites the bindings and the sources file.
set -euo pipefail

REPO="${1:-shdmitry2000/file-to-markdown-convertor}"
LABELLERS="${2:?labellers: GitHub login(s) that may start work by label}"
HOST_ID="${3:-factory-1}"
PACK=dynamous-community.archon-software-factory
CHECKOUT="/root/${REPO#*/}"
OUT="/root/.archon/bindings/$REPO"
export HOME=/root

# 1. Old factory files (the retired template) are untracked in the checkout and
#    block pulling main. Move them aside once; never read them.
cd "$CHECKOUT"
BACKUP=/root/factory-template-backup
if [ ! -d "$BACKUP" ]; then
  mkdir -p "$BACKUP"
  for p in .claude .factory/hooks .ignore FACTORY.md FACTORY_RULES.md MISSION.md engineering.md factory harness; do
    if [ -e "$p" ] && [ -z "$(git ls-files -- "$p" | head -1 || true)" ]; then
      mkdir -p "$BACKUP/$(dirname "$p")"; mv "$p" "$BACKUP/$p"
    fi
  done
  if ! git diff --quiet -- .gitignore; then
    git diff -- .gitignore > "$BACKUP/gitignore.diff"; git checkout -- .gitignore
  fi
  echo "old factory files moved to $BACKUP"
fi
git fetch -q origin
git checkout -q main
git merge -q --ff-only origin/main
echo "checkout: $(git log --oneline -1)"

# 2. Model aliases: the pack's Claude-only run config.
mkdir -p "$OUT"
MODELS="$(find /root/.archon -path '*archon-software-factory*' -name claude-only.yaml 2>/dev/null | head -1)"
[ -n "$MODELS" ] || { echo "claude-only.yaml not found in the installed pack" >&2; exit 1; }
cp "$MODELS" "$OUT/models.yaml"

# 3. Write and register the bindings.
archon pack bindings "$PACK" --repo "github.com/$REPO" --host "$HOST_ID" \
  --labellers "$LABELLERS" --config "$OUT/models.yaml" --out "$OUT" --apply \
  > "$OUT/bindings-apply.log" 2>&1 || { tail -30 "$OUT/bindings-apply.log"; exit 1; }
grep -iE 'added|registered|bindings' "$OUT/bindings-apply.log" | head -12

# 4. One GitHub source, read every 60 s: label intake (order + inspect) and the
#    five CI-wait wakes. Only each file's "binding" object goes in.
python3 - "$OUT" <<'PY'
import glob, json, os, sys
out = sys.argv[1]
kinds = ["order-on-label", "inspect-on-label", "stage-host-after-checks",
         "catchup-after-checks", "land-after-checks", "land-after-branch-green",
         "landed-after-checks"]
bindings = []
for k in kinds:
    files = sorted(glob.glob(os.path.join(out, f"*-{k}-*.json")))
    if len(files) != 1:
        sys.exit(f"expected one *-{k}-*.json in {out}, found {len(files)}")
    bindings.append(json.load(open(files[0]))["binding"])
src = {"version": 1, "sources": [{
    "sourceInstanceId": "github-factory", "module": "archon:github",
    "observe": {"everySeconds": 60},
    "config": {"version": 1, "host": "github.com", "bindings": bindings}}]}
path = os.path.join(out, "sources.json")
with open(path, "w") as f:
    json.dump(src, f, indent=2)
print(f"sources: {path} ({len(bindings)} bindings)")
PY

ENVF=/root/.archon/.env
touch "$ENVF"; chmod 600 "$ENVF"
grep -v '^ARCHON_WEBHOOK_SOURCES=' "$ENVF" > "$ENVF.new" || true
echo "ARCHON_WEBHOOK_SOURCES=$OUT/sources.json" >> "$ENVF.new"
mv "$ENVF.new" "$ENVF"

# 5. Wake loop: a systemd user timer for root, kept alive by linger.
loginctl enable-linger root
for _ in $(seq 20); do [ -S /run/user/0/bus ] && break; sleep 1; done
export XDG_RUNTIME_DIR=/run/user/0 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/0/bus
archon workflow wake schedule install --json
sleep 8
archon workflow wake schedule status --json

# 6. Check everything that is registered.
set +e
archon trigger check > "$OUT/trigger-check.json" 2>&1; rc=$?
set -e
python3 - "$OUT/trigger-check.json" "$rc" <<'PY'
import json, sys
raw = open(sys.argv[1]).read()
try:
    d = json.loads(raw)
except Exception:
    print(raw[-2000:]); sys.exit(0)
def walk(x, path=""):
    if isinstance(x, dict):
        if x.get("problems"):
            print("PROBLEM", path, x.get("problems"))
        for k, v in x.items():
            walk(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            walk(v, f"{path}[{i}]")
walk(d)
top = {k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in d.items()} if isinstance(d, dict) else type(d).__name__
print("trigger check exit", sys.argv[2], top)
for k in ("observing", "unobservedWakes"):
    if isinstance(d, dict) and k in d:
        print(k, json.dumps(d[k])[:600])
PY
