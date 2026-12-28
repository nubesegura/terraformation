#!/usr/bin/env bash
# Checks shared by .github/workflows/ci.yml and local runs, so the two cannot drift.
# Usage (Linux, from anywhere): bash scripts/ci_local.sh [backend|infra|frontend]
#   no argument runs every job in that order; an unknown job exits 2.
# Needs uv, make, cfn-guard and flutter at the versions of scripts/ci/versions.env. PINNED_TOOLS_DIR (default
# ~/.local/share/pinned-tools/bin, when it exists) goes first on PATH. COVERAGE_MIN (default 85) is the minimum
# backend coverage, core and AWS packages combined.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=/dev/null
. "$repo/scripts/ci/versions.env"
tools="${PINNED_TOOLS_DIR:-$HOME/.local/share/pinned-tools/bin}"
if [ -d "$tools" ]; then PATH="$tools:$PATH"; fi
scratch="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/ci-local.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
export SAM_CLI_TELEMETRY=0
unset AWS_PROFILE # no check here may use a personal sign-in
cd "$repo"

fail() { echo "::error::$1" >&2; exit 1; }
need() { # tool, expected version: the first x.y.z printed by `--version` must equal the pin
  local out
  out="$("$1" --version 2>&1 || true)"
  [ "$(grep -oE '[0-9]+(\.[0-9]+){2}' <<<"$out" | head -1 || true)" = "$2" ] ||
    fail "$1 $2 is required (see scripts/ci/versions.env)"
}
new_venv() { # path relative to the repository (the Makefile expects that), then what to install
  uv venv --quiet --clear --python "$PYTHON_VERSION" "$1"
  uv pip install --quiet --python "$1/bin/python" "${@:2}"
}

job_backend() {
  local venv=backend/build/ci-backend
  new_venv "$venv" "ruff==$RUFF_VERSION" "mypy==$MYPY_VERSION" -e backend -e "aws/backend[dev]"
  make lint VENV="$venv"
  # One coverage data file for both runs: the AWS tests cover most of the core, so only the total is measured.
  export COVERAGE_FILE="$scratch/coverage"
  (cd backend && "../$venv/bin/pytest" --cov=terraformation_core --cov-report=)
  make test-core
  (cd aws/backend && "../../$venv/bin/pytest" --cov=terraformation --cov=terraformation_core --cov-append \
    --cov-report=term-missing:skip-covered --cov-fail-under="${COVERAGE_MIN:-85}")
  "$venv/bin/python" scripts/export_openapi.py --check
}

job_infra() {
  local venv=backend/build/ci-infra
  need cfn-guard "$CFN_GUARD_VERSION"
  new_venv "$venv" "cfn-lint==$CFN_LINT_VERSION" "aws-sam-cli==$SAM_CLI_VERSION"
  make cfn-lint sam-validate aws-map-check VENV="$venv"
  make guard
}

job_frontend() {
  need flutter "$FLUTTER_VERSION"
  cd frontend
  flutter pub get
  flutter analyze
  flutter test
  flutter build web --release --no-web-resources-cdn
  cd "$repo"
}

all=(backend infra frontend)
case "${1:-all}" in
  all) for job in "${all[@]}"; do "job_$job"; done ;;
  backend | infra | frontend) "job_$1" ;;
  *) echo "Usage: bash scripts/ci_local.sh [$(IFS='|'; echo "${all[*]}")]" >&2; exit 2 ;;
esac
