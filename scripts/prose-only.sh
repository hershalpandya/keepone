#!/usr/bin/env bash
# Success means the diff is nonempty and every changed path is recognized prose:
# the top-level README.md and Markdown pages under docs/. Nothing in the build
# or tests reads those pages; non-Markdown files under docs/ still run every check.
# --no-renames ensures both sides of a move are classified.
set -u
if [[ $# == 1 && $1 == --cached ]]; then
    comparison=(--cached)
elif [[ $# == 2 ]]; then
    comparison=("$1" "$2")
else
    exit 2
fi

git diff --quiet --no-renames "${comparison[@]}" -- && exit 1
[[ $? == 1 ]] || exit 2
git diff --quiet --no-renames "${comparison[@]}" -- . \
    ':(top,exclude)README.md' ':(glob,exclude)docs/**/*.md'
