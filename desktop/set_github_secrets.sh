#!/bin/sh
# Copy the macOS signing settings in desktop/.env into this repository's GitHub Actions secrets, so the alpha workflow can
# sign and notarize. Values go straight to `gh` on standard input and are not printed.
set -eu
cd "$(dirname "$0")"
REPO=${1:-cgarst/guitar-tab-sync-service}
get() { sed -n "s/^$1=//p" .env | head -n1 | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
for name in DEVELOPER_ID_CERTIFICATE_P12 DEVELOPER_ID_CERTIFICATE_PASSWORD ASC_KEY_ID ASC_ISSUER_ID; do
  value=$(get "$name")
  [ -n "$value" ] || { echo "$name is not set in desktop/.env" >&2; exit 1; }
  printf '%s' "$value" | gh secret set "$name" --repo "$REPO"
done
gh secret set ASC_KEY_CONTENT --repo "$REPO" < "$(get ASC_KEY_PATH)"
