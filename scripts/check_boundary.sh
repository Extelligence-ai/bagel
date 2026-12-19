#!/usr/bin/env bash
# Boundary rule: Bagel speaks to a generic "fleet broker" / "fleet service" and
# never names a specific fleet product in source, docs, settings or tool text.
# Product-specific integration tests live in the product's own repo.
set -euo pipefail
cd "$(dirname "$0")/.."
# Case-insensitive; extend the alternation if a new vendor name must stay out.
# The term list is octal-encoded so the guarded names never appear in this
# public tree (or its grep results) in plaintext.
PATTERN="$(printf '\155\141\164\143\150\141')"
# git grep exits 0 on a match, 1 on no match, and 2+ on an error (not a work
# tree, unreadable index, bad pathspec). Only 1 is a clean scan; an error must
# fail the gate rather than read as "no matches".
status=0
hits=$(git grep -n -i -E "$PATTERN" -- ':!scripts/check_boundary.sh') || status=$?
case "$status" in
  0)
    echo "Boundary rule violated (see AGENTS.md): vendor names are not allowed in Bagel." >&2
    echo "$hits" >&2
    exit 1
    ;;
  1) ;;
  *)
    echo "boundary check could not run: git grep exited $status" >&2
    exit "$status"
    ;;
esac
echo "boundary check passed"
