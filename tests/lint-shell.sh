#!/bin/bash
# Lint every tracked shell script: shellcheck, then a bash -n syntax check.
#
# The single definition of the shell lint. .github/workflows/shellcheck.yml
# and the pre-commit/pre-push hooks all call this, so a green hook means a
# green CI run by construction — the lint used to live only in CI, and
# warnings were found by a failure email after the push.
#
# Severity floor is "warning": style/info findings on thousands of lines of
# existing bash would be noise; warnings and errors are real bugs (unquoted
# expansions, traps that expand too early, bad test syntax).
#   SC1091: sourced files aren't followed (modules source each other
#           through variables shellcheck can't resolve).
#   SC2317: false positives from `set -e` + trap-style helpers.

set -u

cd "$(git rev-parse --show-toplevel)" || exit 1

if ! command -v shellcheck >/dev/null 2>&1; then
    echo "shellcheck not installed (brew install shellcheck / apt-get install shellcheck)" >&2
    exit 1
fi

scripts=()
while IFS= read -r f; do
    [ -f "$f" ] && scripts+=("$f")
done < <(git ls-files '*.sh' 'tools/bs5c-support')

printf 'Linting %d scripts\n' "${#scripts[@]}"

fail=0
shellcheck --severity=warning --exclude=SC1091,SC2317 --shell=bash "${scripts[@]}" || fail=1

for f in "${scripts[@]}"; do
    bash -n "$f" || { echo "SYNTAX ERROR: $f"; fail=1; }
done

exit "$fail"
