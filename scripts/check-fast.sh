#!/usr/bin/env bash
set -euo pipefail
uvx --offline ruff==0.17.8 check .
uvx --offline ruff==0.17.8 format --check .
shopt -s globstar nullglob
scripts=(**/*.sh .githooks/pre-*)
for file in "${scripts[@]}"; do bash -n "$file"; done
uvx --offline --from shellcheck-py==0.12.0.1 shellcheck -x -s bash "${scripts[@]}"
