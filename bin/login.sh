#!/usr/bin/env bash
# Sign in once and keep the factory's credentials inside this repo folder only.
#   bin/login.sh            ask for whatever is missing
#   bin/login.sh --redo     ask again for everything
#   bin/login.sh --check    report what is there, change nothing
#   bin/login.sh --gcloud   Google Cloud only: sign in, or sign in again when Google asks
#                           for the password (says which account; browser by default)
#
# Everything lands in <repo>/.factory-secrets/ (mode 700, files 600). The tools' own
# config is pointed inside that folder too (GH_CONFIG_DIR, CLAUDE_CONFIG_DIR, and through
# bin/gcp/env.sh CLOUDSDK_CONFIG, DOCKER_CONFIG and gcloud's SSH keys), so a sign-in writes
# nothing to ~/.config/gh, ~/.claude, ~/.config/gcloud, ~/.ssh or ~/.docker. The folder is git-ignored and denied to agents
# in .claude/settings.json. Override the location with FACTORY_SECRETS_DIR (must stay inside
# the repo). Tokens are read with `read -s` and never put on a command line.
#
#   gcloud/             Google Cloud login and config (gcloud auth login)
#   gh_token            GitHub token (web sign-in, or a pasted fine-grained token)
#   claude_token        long-lived Claude subscription token (`claude setup-token`)
#   anthropic_api_key   or an Anthropic API key instead of the subscription token
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
DIR=${FACTORY_SECRETS_DIR:-$ROOT/.factory-secrets}
mkdir -p "$DIR"
DIR=$(cd "$DIR" && pwd -P)
case "$DIR/" in "$ROOT"/*) ;; *) echo "FACTORY_SECRETS_DIR must be inside $ROOT" >&2; exit 1;; esac
export FACTORY_SECRETS_DIR=$DIR
source "$ROOT/bin/gcp/env.sh"
PROJECT=${PROJECT:-me-sb-dgcp-dpoc-pocyosh-pr}
chmod 700 "$DIR"
umask 077
MODE=${1:-}

git -C "$ROOT" check-ignore -q "$DIR/x" || { echo "refusing: $DIR is not git-ignored" >&2; exit 1; }

have() { [ -s "$DIR/$1" ]; }
save() {   # save NAME VALUE  (value never echoed)
  printf '%s\n' "$2" > "$DIR/$1.tmp" && chmod 600 "$DIR/$1.tmp" && mv "$DIR/$1.tmp" "$DIR/$1"
}
ask_secret() {  # ask_secret PROMPT -> REPLY (hidden)
  local v; read -r -s -p "$1: " v; echo >&2; REPLY=$v
}
choose() {  # choose "question" opt1 opt2 ... -> REPLY = chosen number
  local q=$1; shift; local i=1
  echo "$q"; for o in "$@"; do echo "  $i) $o"; i=$((i+1)); done
  while :; do read -r -p "choice [1]: " REPLY; REPLY=${REPLY:-1}
    [[ $REPLY =~ ^[0-9]+$ ]] && [ "$REPLY" -ge 1 ] && [ "$REPLY" -le $# ] && return; done
}

github_status() {
  have gh_token || { echo "github: missing"; return 1; }
  local who; who=$(GH_CONFIG_DIR="$DIR/gh" GH_TOKEN=$(cat "$DIR/gh_token") gh api user -q .login 2>/dev/null) \
    && echo "github: ok ($who)" || { echo "github: token rejected"; return 1; }
}
gcloud_status() {
  local st who; st=$(gcp_auth_state); who=${st#* }
  case $st in
    missing) echo "gcloud: missing"; return 1;;
    reauth*) echo "gcloud: $who must sign in again (password or security key): bin/login.sh --gcloud"; return 1;;
    error*)  echo "gcloud: $who cannot get a token"; return 1;;
  esac
  gcloud projects describe "$PROJECT" --format='value(projectId)' >/dev/null 2>&1 \
    && echo "gcloud: ok ($who, $PROJECT)" || { echo "gcloud: $who cannot read $PROJECT"; return 1; }
}
claude_status() {
  if have claude_token; then
    [[ $(cat "$DIR/claude_token") == sk-ant-oat* ]] && echo "claude: subscription token" || { echo "claude: claude_token has an unexpected format"; return 1; }
  elif have anthropic_api_key; then
    [[ $(cat "$DIR/anthropic_api_key") == sk-ant-* ]] && echo "claude: API key" || { echo "claude: anthropic_api_key has an unexpected format"; return 1; }
  else echo "claude: missing"; return 1; fi
}

if [ "$MODE" = --check ]; then
  echo "secrets: $DIR"; rc=0
  gcloud_status || rc=1; github_status || rc=1; claude_status || rc=1; exit $rc
fi
[ "$MODE" = --redo ] && rm -rf "$DIR/gh_token" "$DIR/claude_token" "$DIR/anthropic_api_key" "$DIR/gcloud" "$DIR/docker" "$DIR/gh" "$DIR/claude" "$DIR/home"

# ---- Google Cloud ---------------------------------------------------------
gcloud_signin() {
  local st who; st=$(gcp_auth_state); who=""
  case $st in reauth*|error*) who=${st#* };; esac
  mkdir -p "$CLOUDSDK_CONFIG"
  if [ -n "$who" ]; then
    echo "Google Cloud: $who must sign in again (project $PROJECT)."
    echo "Google asks for this account's password or security key."
    choose "How:" \
      "In the browser, as $who (recommended; also refreshes application-default credentials)" \
      "Password prompt in this terminal (gcloud asks for $who's password)" \
      "On a machine without a browser (prints a link to open elsewhere)"
    case $REPLY in
      1) gcloud auth login "$who" --update-adc --force;;
      2) echo "Password for $who:"; gcloud auth print-access-token >/dev/null;;
      3) gcloud auth login "$who" --no-launch-browser --update-adc --force;;
    esac
  else
    choose "Google Cloud sign-in (project $PROJECT):" \
      "Sign in with the browser (gcloud auth login + application-default login)" \
      "Sign in on a machine without a browser (gcloud auth login --no-launch-browser)"
    if [ "$REPLY" = 1 ]; then gcloud auth login --update-adc; else gcloud auth login --no-launch-browser --update-adc; fi
  fi
  gcloud config set project "$PROJECT" >/dev/null 2>&1
  gcloud config set compute/zone "${ZONE:-me-west1-a}" >/dev/null 2>&1
  gcloud_status || { echo "Google Cloud sign-in did not give access to $PROJECT; run again." >&2; exit 1; }
}
if [ "$MODE" = --gcloud ]; then
  gcloud_status 2>/dev/null && exit 0
  gcloud_signin; exit 0
fi
gcloud_status >/dev/null 2>&1 || gcloud_signin

# ---- GitHub ---------------------------------------------------------------
if ! github_status >/dev/null 2>&1; then
  choose "GitHub sign-in for the factory:" \
    "Sign in with the browser (gh web login; token scoped repo + workflow)" \
    "Paste a fine-grained token (only the app repo: Contents, Pull requests, Workflows read/write)"
  if [ "$REPLY" = 1 ]; then
    rm -rf "$DIR/gh"
    GH_CONFIG_DIR="$DIR/gh" gh auth login --hostname github.com --git-protocol https --web -s workflow
    save gh_token "$(GH_CONFIG_DIR="$DIR/gh" gh auth token --hostname github.com)"
  else
    echo "Create it at https://github.com/settings/personal-access-tokens/new"
    ask_secret "GitHub token (hidden)"; save gh_token "$REPLY"
  fi
  github_status || { rm -f "$DIR/gh_token"; echo "GitHub token did not work; run again." >&2; exit 1; }
fi

# ---- Claude / coding agent -----------------------------------------------
if ! claude_status >/dev/null 2>&1; then
  choose "Coding agent sign-in:" \
    "Sign in with your Claude subscription (claude setup-token, opens the browser)" \
    "Paste a long-lived token you already made with claude setup-token" \
    "Paste an Anthropic API key (Console, pay per use)"
  case $REPLY in
    1) echo "A browser opens. When the token is printed, copy it; you will paste it next."
       CLAUDE_CONFIG_DIR="$DIR/claude" claude setup-token || true
       ask_secret "Paste the token (hidden)"; save claude_token "$REPLY"; rm -f "$DIR/anthropic_api_key";;
    2) ask_secret "Claude token (hidden)"; save claude_token "$REPLY"; rm -f "$DIR/anthropic_api_key";;
    3) ask_secret "Anthropic API key (hidden)"; save anthropic_api_key "$REPLY"; rm -f "$DIR/claude_token";;
  esac
  claude_status || { rm -f "$DIR/claude_token" "$DIR/anthropic_api_key"; echo "That did not look like a Claude token or API key; run again." >&2; exit 1; }
fi

echo "secrets: $DIR"; gcloud_status; github_status; claude_status
echo "Next: bin/gcp/push-logins.sh   (or bin/gcp/rebuild.sh after a sweep)"
