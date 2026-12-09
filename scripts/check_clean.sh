#!/usr/bin/env bash
# Hygiene gate for a public repo. Two layers:
#  1. Generic (always, also in CI): unfilled placeholders, 12-digit cloud account ids,
#     the owner handle anywhere but in this repo's own path, and gitleaks over history + tree.
#  2. Private (maintainers, before every push): extended regexes, one per line, read from the
#     file in $CHECK_CLEAN_PRIVATE. That file lives OUTSIDE the repo on purpose: a public list of
#     forbidden names is itself a leak. Optional tab + comma-separated path globs after a pattern
#     = files allowed to contain it (`LICENSE,README.md`). The private layer also scans this
#     script, so the list can't creep back in.
#
# Usage: scripts/check_clean.sh
#        CHECK_CLEAN_PRIVATE=/path/patterns.txt scripts/check_clean.sh --require-private
#        ALLOW_NO_GITLEAKS=1 ...  (local only; prints that the secret scan was skipped)
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
self="scripts/check_clean.sh"
require_private=0
[ "${1:-}" = "--require-private" ] && require_private=1
fail=0

all=()
while IFS= read -r f; do all+=("$f"); done < <(git ls-files -co --exclude-standard)
others=()
for f in "${all[@]}"; do [ "$f" = "$self" ] || others+=("$f"); done

report() {  # $1 = label, $2 = grep hits (not a pipe: a subshell would lose fail=1)
  local hits="$2"
  if [ -n "$hits" ]; then
    echo "::error::$1:"
    echo "$hits" | sed 's/^/  /'
    fail=1
  fi
}

drop_allowed() {  # $1 = comma-separated path globs, $2 = grep hits; prints the hits whose file
  # matches none of them. Split here: a `|` inside a variable is not an alternative in `case`.
  local h g keep
  local -a globs
  IFS=',' read -r -a globs <<< "$1"
  while IFS= read -r h; do
    keep=1
    for g in "${globs[@]}"; do
      # shellcheck disable=SC2254
      case "${h%%:*}" in $g) keep=0; break ;; esac
    done
    if [ "$keep" = 1 ]; then echo "$h"; fi
  done <<< "$2"
}

# Placeholders are case-sensitive: `<NAME>` in docs is a legitimate variable suffix.
report "unfilled placeholder" \
  "$(grep -nEH -- '<owner>/<name>|<copyright holder>|TODO\(desarail\)' "${others[@]}" 2>/dev/null || true)"
report "12-digit number (cloud account id?)" \
  "$(grep -nEH -- '\b[0-9]{12}\b' "${others[@]}" 2>/dev/null || true)"
report "owner handle outside of 'karim090/DesaRail' and the author's public e-mail" \
  "$(grep -nEiH -- 'karim090' "${others[@]}" 2>/dev/null | grep -viE 'karim090/DesaRail|karim090@gmail\.com' || true)"

report "build artifacts tracked (bytecode, caches)" \
  "$(git ls-files | grep -E '(^|/)__pycache__/|\.py[co]$|(^|/)\.pytest_cache/' || true)"

if [ -n "${CHECK_CLEAN_PRIVATE:-}" ]; then
  if [ ! -r "$CHECK_CLEAN_PRIVATE" ]; then
    echo "::error::CHECK_CLEAN_PRIVATE=$CHECK_CLEAN_PRIVATE is not readable"
    fail=1
  else
    n=0
    while IFS=$'\t' read -r p allow || [ -n "$p" ]; do
      case "$p" in ''|'#'*) continue ;; esac
      n=$((n + 1))
      hits=$(grep -nEiH -- "$p" "${all[@]}" 2>/dev/null || true)
      if [ -n "${allow:-}" ] && [ -n "$hits" ]; then
        hits=$(drop_allowed "$allow" "$hits")
      fi
      # Never echo the private pattern itself: CI logs of a fork could be public.
      report "private pattern #$n matched" "$hits"
    done < "$CHECK_CLEAN_PRIVATE"
    echo "check_clean: private list checked ($n patterns)"
  fi
elif [ "$require_private" = "1" ]; then
  echo "::error::--require-private given but CHECK_CLEAN_PRIVATE is not set"
  fail=1
else
  echo "check_clean: private list NOT checked (set CHECK_CLEAN_PRIVATE before publishing)"
fi

if command -v gitleaks >/dev/null 2>&1; then
  # Whole history plus the working tree: a secret removed in a later commit is still public.
  gitleaks git --no-banner --redact . || fail=1
  gitleaks dir --no-banner --redact . || fail=1
elif [ "${ALLOW_NO_GITLEAKS:-}" = "1" ]; then
  echo "::warning::gitleaks NOT installed: secret scan SKIPPED. Do not publish on this result."
else
  echo "::error::gitleaks not installed (ALLOW_NO_GITLEAKS=1 skips it locally, never in CI)"
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  echo "check_clean: FAILED"
  exit 1
fi
echo "check_clean: OK"
