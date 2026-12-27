#!/usr/bin/env bash
set -euo pipefail
classifier="$PWD/scripts/prose-only.sh"
repo=$(mktemp -d)
trap 'rm -rf "$repo"' EXIT
# Hooks export Git variables referring to the caller's repository.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
cd "$repo"
git init -q
git config user.name Test
git config user.email test@example.invalid
git config core.hooksPath /dev/null
mkdir -p docs/notes src/keepone
touch README.md docs/notes/guide.md src/keepone/cli.py
git add .
git commit -qm baseline

expect_full() {
    if bash "$classifier" "$@"; then
        echo "Unexpected prose-only classification for $*" >&2
        exit 1
    fi
}

# Empty diff is not prose-only.
expect_full --cached

# README.md only is prose-only.
echo change >> README.md
git add README.md
bash "$classifier" --cached

# Renamed Markdown under docs/ is prose-only.
git mv docs/notes/guide.md "docs/notes/renamed guide.md"
git commit -qam prose
bash "$classifier" HEAD^ HEAD

# Invalid ref fails closed.
expect_full missing-ref HEAD

# Deleting Markdown under docs/ is prose-only.
git rm -q 'docs/notes/renamed guide.md'
bash "$classifier" --cached
git reset -q --hard HEAD

# Moving code into docs/*.md is NOT prose-only (--no-renames catches the source path).
git mv src/keepone/cli.py docs/cli.md
expect_full --cached
git reset -q --hard HEAD

# Moving README.md into src/ is NOT prose-only.
git mv README.md src/README.md
expect_full --cached
git reset -q --hard HEAD

# Non-Markdown file under docs/ is NOT prose-only.
touch docs/fixture.json
git add docs/fixture.json
expect_full --cached
git reset -q --hard HEAD
git clean -qfd

# Mixed prose + code is NOT prose-only.
echo change >> README.md
echo "# change" >> src/keepone/cli.py
git add README.md src/keepone/cli.py
expect_full --cached
