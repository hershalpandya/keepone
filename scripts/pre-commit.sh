#!/usr/bin/env bash
# Run staged-file-scoped pre-commit checks, or print them with --dry-run.
set -euo pipefail

dry_run=0
case "${1:-}" in
  "") ;;
  --dry-run) dry_run=1 ;;
  *) echo "Usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

script_dir=$(cd "$(dirname "$0")" && pwd)

# Privacy guard (REQUIREMENTS.md P8): never commit personal catalogs, plans, rules, tag exports, or cloud listings.
blocked_private=()
while IFS= read -r -d '' path; do
  base=$(printf '%s' "${path##*/}" | tr '[:upper:]' '[:lower:]')
  case "$base" in
    *.db | *.db-wal | *.db-shm | *.csv | *.jsonl | rules*.toml | cloud-delete-*.txt | *.lsjson)
      blocked_private+=("$path")
      ;;
  esac
done < <(git diff --cached --name-only --diff-filter=ACMR --no-renames -z)

if [[ ${#blocked_private[@]} -gt 0 ]]; then
  printf 'Refusing to commit private KeepOne data file(s):\n' >&2
  printf '  %s\n' "${blocked_private[@]}" >&2
  exit 1
fi

if bash "$script_dir/prose-only.sh" --cached; then
  exit 0
fi

# Resolve how to invoke Python dev tools: prefer local .venv, then uv, then PATH.
run_py_tool() {
  local tool=$1
  shift
  if [[ $dry_run == 1 ]]; then
    printf '%s\n' "$tool${*:+ $*}"
    return 0
  fi
  if [[ -x .venv/bin/$tool ]]; then
    ".venv/bin/$tool" "$@"
  elif command -v "$tool" >/dev/null 2>&1; then
    "$tool" "$@"
  elif command -v uv >/dev/null 2>&1; then
    uv run --extra dev "$tool" "$@"
  else
    printf 'Missing %s. Create .venv and install dev tools: pip install -e ".[dev]"\n' "$tool" >&2
    exit 1
  fi
}

run_cmd() {
  if [[ $dry_run == 1 ]]; then
    printf '%s\n' "$*"
  else
    "$@"
  fi
}

run_python=0
run_prose_only_test=0
run_pre_commit_scope_test=0

while IFS= read -r -d '' path; do
  case "$path" in
    src/* | tests/*.py | pyproject.toml)
      run_python=1
      ;;
  esac

  case "$path" in
    scripts/prose-only.sh | tests/prose-only.sh)
      run_prose_only_test=1
      ;;
    scripts/pre-commit.sh | .githooks/pre-commit | tests/pre-commit-scope.sh)
      run_pre_commit_scope_test=1
      ;;
  esac
done < <(git diff --cached --name-only --no-renames -z)

if [[ $run_prose_only_test == 1 ]]; then
  run_cmd bash tests/prose-only.sh
fi
if [[ $run_pre_commit_scope_test == 1 ]]; then
  run_cmd bash tests/pre-commit-scope.sh
fi
if [[ $run_python == 1 ]]; then
  run_py_tool ruff check src tests
  run_py_tool mypy
  run_py_tool pytest -q
fi
