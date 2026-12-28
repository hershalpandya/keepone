#!/usr/bin/env bash
set -euo pipefail

pre_commit="$PWD/scripts/pre-commit.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE

repo="$work/repo"
mkdir -p "$repo"
cd "$repo"
git init -q
git config user.name Test
git config user.email test@example.invalid
git config core.hooksPath /dev/null

mkdir -p .githooks .github/workflows docs scripts src/keepone tests
touch \
  README.md \
  .githooks/pre-commit \
  .github/workflows/ci.yml \
  docs/PLAN.md \
  pyproject.toml \
  scripts/prose-only.sh \
  scripts/pre-commit.sh \
  src/keepone/cli.py \
  tests/test_hashing.py \
  tests/prose-only.sh \
  tests/pre-commit-scope.sh

git add .
git commit -qm baseline

assert_plan() {
  local label=$1 expected=$2 actual
  actual=$(bash "$pre_commit" --dry-run)
  if [[ $actual != "$expected" ]]; then
    printf 'Scope mismatch for %s:\n--- expected ---\n%s\n--- actual ---\n%s\n' \
      "$label" "$expected" "$actual" >&2
    exit 1
  fi
}

reset_index() {
  git reset -q --hard HEAD
  git clean -qfd
}

# Prose-only commit exits early with zero checks.
echo change >> README.md
echo change >> docs/PLAN.md
git add README.md docs/PLAN.md
assert_plan "prose-only" ""
reset_index

# Python source edit runs ruff, mypy, and pytest.
echo "# change" >> src/keepone/cli.py
git add src/keepone/cli.py
assert_plan "python-src" $'ruff check src tests\nmypy\npytest -q'
reset_index

# Python test edit runs ruff, mypy, and pytest.
echo "# change" >> tests/test_hashing.py
git add tests/test_hashing.py
assert_plan "python-test" $'ruff check src tests\nmypy\npytest -q'
reset_index

# pyproject.toml edit runs ruff, mypy, and pytest.
echo "# change" >> pyproject.toml
git add pyproject.toml
assert_plan "pyproject" $'ruff check src tests\nmypy\npytest -q'
reset_index

# Pre-commit hook edit runs pre-commit scope test only.
echo "# change" >> .githooks/pre-commit
git add .githooks/pre-commit
assert_plan "githook" 'bash tests/pre-commit-scope.sh'
reset_index

# prose-only.sh edit runs prose-only test only.
echo "# change" >> scripts/prose-only.sh
git add scripts/prose-only.sh
assert_plan "prose-only-script" 'bash tests/prose-only.sh'
reset_index

# Mixed prose + Python + hook edit runs all matching checks.
echo change >> README.md
echo "# change" >> src/keepone/cli.py
echo "# change" >> scripts/pre-commit.sh
git add README.md src/keepone/cli.py scripts/pre-commit.sh
assert_plan "mixed" $'bash tests/pre-commit-scope.sh\nruff check src tests\nmypy\npytest -q'
reset_index

# Privacy guard (P8): staging private catalogs, plans, or cloud listings fails.
for private_file in catalog.db plan-2026.csv Cleanup.CSV organize.csv tags.jsonl rules.toml \
  cloud-delete-gdrive.txt gdrive.lsjson; do
  touch "$private_file"
  git add -f "$private_file"
  if bash "$pre_commit" --dry-run >/dev/null 2>&1; then
    echo "Expected privacy guard to block $private_file" >&2
    exit 1
  fi
  reset_index
done
