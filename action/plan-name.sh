#!/usr/bin/env bash
# Prints `name=<plan artifact name>` for $GITHUB_OUTPUT from the plan-name input: every `/`
# becomes `-` (a matrix job names its plan after its manifest id, `stripe/stripe-...`),
# and the result may hold only letters, digits, `.`, `_` and `-`, at most 200 characters.
set -euo pipefail
export LC_ALL=C  # byte ranges in the pattern below, whatever the runner's locale

name="${APIMEND_PLAN_NAME:-}"
name="${name//\//-}"
if [[ ! "$name" =~ ^[A-Za-z0-9._-]{1,200}$ ]]; then
  echo "apimend: plan-name may hold only letters, digits, '.', '_', '-' and '/' (as '-'), 1 to 200 characters" >&2
  exit 2
fi
printf 'name=%s\n' "$name"
