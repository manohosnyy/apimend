#!/usr/bin/env bash
# Builds the `apimend prepare`, `publish`, `respond` or `registry detect` command line from
# the action's inputs.
# Every input is one argv element: nothing is re-parsed by the shell, globbed or split
# (except pass-env names).
set -euo pipefail

cmd="${INPUT_COMMAND:-}"
case "$cmd" in
  prepare | publish | respond | detect) ;;
  run | "")
    echo "apimend: the Action now runs as two jobs (prepare, publish); see examples/workflows/apimend.yml" >&2
    exit 2
    ;;
  *)
    echo "apimend: unknown command: $cmd (expected detect, prepare, publish or respond)" >&2
    exit 2
    ;;
esac

# The plan prepare uploads and publish downloads: both paths are fixed by the Action.
plan_file="${RUNNER_TEMP:-}/apimend-plan.json"
plan_dir_file="${RUNNER_TEMP:-}/apimend-plan/apimend-plan.json"

if [[ "$cmd" == "detect" ]]; then
  # No manifest, token or model keys: it reads the checkout's Python files and the bundled
  # registry, and downloads the public specs of the releases it checks. The readable report
  # goes to stderr, the log; stdout is `manifests=` and `static=` for $GITHUB_OUTPUT, each
  # a JSON array that may hold only registry ids. One run gives both: each release it
  # checks is a scan.
  outputs="$(uv run --locked --project "$GITHUB_ACTION_PATH" apimend registry detect "$INPUT_WORKING_DIRECTORY" --check --github-output)"
  LC_ALL=C  # byte ranges in the pattern below, whatever the runner's locale
  id='"[A-Za-z0-9._/-]+"'
  ids="\\[($id(, $id)*)?\\]"
  if [[ ! "$outputs" =~ ^manifests=$ids$'\n'static=$ids$ ]]; then
    echo "apimend: detect did not print two JSON arrays of manifest ids" >&2
    exit 1
  fi
  printf '%s\n' "$outputs"
  exit 0
fi

if [[ -z "${INPUT_MANIFEST:-}" ]]; then
  echo "apimend: the manifest input is required for $cmd" >&2
  exit 2
fi

if [[ "$cmd" == "publish" ]]; then
  : "${RUNNER_TEMP:?apimend: RUNNER_TEMP is not set}"
  # Publish reads the same working-directory, config and manifest inputs as prepare, each
  # one argv element, so both jobs name the same checkout-relative paths; it refuses a
  # plan that names others. It takes no specs, interpreter or test environment: it runs
  # no repo code.
  args=(publish "$plan_dir_file" --working-directory "$INPUT_WORKING_DIRECTORY")
  if [[ -n "${INPUT_CONFIG:-}" ]]; then
    args+=(--config "$INPUT_CONFIG")
  fi
  case "${APIMEND_PUBLISH_STEP:-}" in
    base) args+=(--base-only) ;;
    send) args+=(--manifest "$INPUT_MANIFEST" --checkout ".apimend-publish") ;;
    *)
      echo "apimend: publish runs inside the Action only" >&2
      exit 2
      ;;
  esac
  exec uv run --locked --project "$GITHUB_ACTION_PATH" apimend "${args[@]}"
fi

# `info`, so the job's log shows what a model is being asked about: a slow model can take
# minutes for each change, and the default level prints nothing meanwhile.
args=(
  --log-level info
  "$cmd" "$INPUT_WORKING_DIRECTORY"
  --manifest "$INPUT_MANIFEST"
)
if [[ "$cmd" == "prepare" || "$cmd" == "respond" ]]; then
  : "${RUNNER_TEMP:?apimend: RUNNER_TEMP is not set}"
  # Both write the plan the publish job re-checks. Publish reads working-directory
  # relative to its own checkout (or, for respond, its own fetch) at the workspace root.
  if [[ "$INPUT_WORKING_DIRECTORY" == /* ]]; then
    echo "apimend: apimend prepare in the Action needs the repository checked out at the workspace root, with working-directory and config relative to it" >&2
    exit 2
  fi
  args+=(--plan-out "$plan_file")
fi
# Empty spec inputs: apimend fetches the specs the manifest pins.
if [[ -n "${INPUT_SPEC:-}" ]]; then
  args+=(--spec "$INPUT_SPEC")
fi
if [[ -n "${INPUT_TO_SPEC:-}" ]]; then
  args+=(--to-spec "$INPUT_TO_SPEC")
fi
if [[ -n "${INPUT_CONFIG:-}" ]]; then
  args+=(--config "$INPUT_CONFIG")
fi
if [[ -n "${INPUT_PYTHON:-}" ]]; then
  args+=(--python "$INPUT_PYTHON")
fi
if [[ "$cmd" == "prepare" && -n "${INPUT_ANALYSIS:-}" ]]; then
  args+=(--analysis "$INPUT_ANALYSIS")
fi
set -f  # no globbing while splitting the pass-env names
for name in ${INPUT_PASS_ENV:-}; do
  if [[ ! "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "apimend: invalid pass-env name: $name" >&2
    exit 2
  fi
  args+=(--pass-env "$name")
done
set +f
if [[ "$cmd" == "respond" ]]; then
  args+=(--event "$GITHUB_EVENT_PATH")
fi

exec uv run --locked --project "$GITHUB_ACTION_PATH" apimend "${args[@]}"
