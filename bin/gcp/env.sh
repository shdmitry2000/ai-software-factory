# Sourced by every Mac-side script that talks to GCP, and by hand (bash or zsh) before
# typing gcloud commands. Keeps gcloud's login and config, the SSH key and known-hosts file
# it makes for `gcloud compute ssh`, and docker's registry login inside
# <repo>/.factory-secrets, so nothing is written to ~/.config/gcloud, ~/.ssh or ~/.docker.
# Sign in with bin/login.sh.
if [ -n "${ZSH_VERSION:-}" ]; then eval '_factory_env=${(%):-%x}'; else _factory_env=${BASH_SOURCE[0]}; fi
FACTORY_ROOT=$(cd "$(dirname "$_factory_env")/../.." && pwd -P)
unset _factory_env
FACTORY_SECRETS_DIR=${FACTORY_SECRETS_DIR:-$FACTORY_ROOT/.factory-secrets}
export FACTORY_ROOT FACTORY_SECRETS_DIR
export CLOUDSDK_CONFIG=$FACTORY_SECRETS_DIR/gcloud
export DOCKER_CONFIG=$FACTORY_SECRETS_DIR/docker
export KUBECONFIG=$FACTORY_SECRETS_DIR/home/.kube/config
# gcloud derives ~/.ssh/google_compute_* from HOME; give it a home inside the folder.
gcloud() { HOME="$FACTORY_SECRETS_DIR/home" command gcloud "$@"; }
[ -n "${BASH_VERSION:-}" ] && export -f gcloud

# gcp_auth_state: one line, never prompts.
#   ok ACCOUNT | reauth ACCOUNT (Google wants the password or security key again) |
#   missing | error ACCOUNT
gcp_auth_state() {
  local who err
  who=$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -1)
  [ -n "$who" ] || { echo "missing"; return 1; }
  if err=$(gcloud auth print-access-token --quiet 2>&1 >/dev/null </dev/null); then echo "ok $who"; return 0; fi
  case $err in *[Rr]eauth*|*"cannot prompt"*|*invalid_grant*|*"gcloud auth login"*) echo "reauth $who";; *) echo "error $who";; esac
  return 1
}

# gcp_require: stop a script early, saying which account must sign in and how.
gcp_require() {
  local st; st=$(gcp_auth_state) && return 0
  case $st in
    reauth*) echo "Google Cloud: ${st#reauth } must sign in again (Google asks for its password or security key)." >&2;;
    missing) echo "Google Cloud: no account is signed in for this repo." >&2;;
    *)       echo "Google Cloud: ${st#error } cannot get a token (network or account problem)." >&2;;
  esac
  echo "Run: bin/login.sh --gcloud   (opens the browser; or choose the terminal password prompt)" >&2
  return 1
}
true
