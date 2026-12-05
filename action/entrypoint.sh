#!/usr/bin/env bash
# Builds the `apimend run` (or `apimend respond`) command line from the action's inputs. Every input is one
# argv element: nothing is re-parsed by the shell, globbed or split (except pass-env names).
set -euo pipefail

command="${INPUT_COMMAND:-run}"
if [[ "$command" != "run" && "$command" != "respond" ]]; then
  echo "apimend: unknown command: $command (expected run or respond)" >&2
  exit 2
fi

args=(
  "$command" "$INPUT_WORKING_DIRECTORY"
  --manifest "$INPUT_MANIFEST"
)
# Empty spec inputs: apimend fetches the specs the manifest pins.
if [[ -n "$INPUT_SPEC" ]]; then
  args+=(--spec "$INPUT_SPEC")
fi
if [[ -n "$INPUT_TO_SPEC" ]]; then
  args+=(--to-spec "$INPUT_TO_SPEC")
fi
if [[ -n "$INPUT_CONFIG" ]]; then
  args+=(--config "$INPUT_CONFIG")
fi
if [[ -n "$INPUT_PYTHON" ]]; then
  args+=(--python "$INPUT_PYTHON")
fi
set -f  # no globbing while splitting the pass-env names
for name in $INPUT_PASS_ENV; do
  if [[ ! "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "apimend: invalid pass-env name: $name" >&2
    exit 2
  fi
  args+=(--pass-env "$name")
done
set +f
if [[ "$command" == "respond" ]]; then
  args+=(--event "$GITHUB_EVENT_PATH")
fi

exec uv run --locked --project "$GITHUB_ACTION_PATH/.." apimend "${args[@]}"
