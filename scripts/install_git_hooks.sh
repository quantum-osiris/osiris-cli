#!/bin/sh
# Point this clone at the versioned hooks in .githooks/ (SYS-024 commit-message gate).
set -eu
cd "$(git rev-parse --show-toplevel)"
git config core.hooksPath .githooks
echo "core.hooksPath -> .githooks ($(ls .githooks | tr '\n' ' '))"
