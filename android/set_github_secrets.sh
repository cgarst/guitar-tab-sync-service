#!/bin/sh
# Copy the Android release key into this repository's GitHub Actions secrets, so the release workflow can sign the APK.
# The key is the one MajesticTab is signed with, as its .env names it. Values go straight to `gh` on standard input and
# are not printed.   set_github_secrets.sh [owner/repo]     MAJESTICTAB_ENV names another .env
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${1:-cgarst/guitar-tab-sync-service}
ENV_FILE=${MAJESTICTAB_ENV:-$HERE/../../MajesticTab/.env}
# The value as MajesticTab's build reads it: trimmed, without surrounding quotes, nothing expanded.
get() {
  sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$ENV_FILE" | head -n1 | tr -d '\r' |
    sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}
file=$(get ANDROID_KEYSTORE_FILE)
password=$(get ANDROID_KEYSTORE_PASSWORD)
alias=$(get ANDROID_KEY_ALIAS)
key_password=$(get ANDROID_KEY_PASSWORD)
[ -f "$file" ] && [ -n "$password" ] && [ -n "$alias" ] || { echo "the Android key is not set in $ENV_FILE" >&2; exit 1; }
base64 < "$file" | gh secret set ANDROID_KEYSTORE_B64 --repo "$REPO"
printf '%s' "$password" | gh secret set ANDROID_KEYSTORE_PASSWORD --repo "$REPO"
printf '%s' "$alias" | gh secret set ANDROID_KEY_ALIAS --repo "$REPO"
printf '%s' "${key_password:-$password}" | gh secret set ANDROID_KEY_PASSWORD --repo "$REPO"
