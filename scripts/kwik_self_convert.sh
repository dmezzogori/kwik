#!/bin/bash
# Convert kwik 1.18 with `kwik-migrate` and run its converted tests on the 2.0 code.
#
#     scripts/kwik_self_convert.sh [--keep DIR]
#
# It needs Docker, for the PostgreSQL of the tests. The 2.0 code is that of this repository; KWIK_2_0=DIR takes another
# checkout. Before the swap that is the tree that `swap_next.py --into` makes, after it the files as they are.
#
# There are two conversions, each after `prepare query`. The tests alone are converted as those of an application, which
# has kwik as a library, and these are run. The whole of kwik is converted beside them, for its CRUD modules and its
# report: there kwik's own definitions win over the API table, so what the table says of a call or an import is missing.
#
# Each test file runs alone, since the tables that one creates can hide that another creates none. WORKERS=N sets how
# many run at a time (default 5). Everything is in one directory, which is deleted at the end; with --keep it is DIR and
# stays: the reports (*.json), the diffs (*.diff), the junit files (junit/) and the trees.
#
# The exit status says whether the script went through. Tests that fail do not change it: most of kwik's own tests need
# the edits that the report asks for.
set -euo pipefail

VERSION=v1.18.0
ROOT=$(cd "$(dirname "$0")/.." && pwd)
NEXT=$(cd "${KWIK_2_0:-$ROOT}" && pwd)

fail() {
  echo "kwik_self_convert: $1" >&2
  exit 2
}

case $# in
  0)
    WORK=$(mktemp -d)
    trap 'rm -rf -- "$WORK"' EXIT
    ;;
  2)
    [ "$1" = --keep ] || fail "unknown option $1"
    mkdir -p "$2"
    WORK=$(cd "$2" && pwd)
    [ -z "$(ls -A "$WORK")" ] || fail "$WORK is not empty"
    ;;
  *) fail "usage: scripts/kwik_self_convert.sh [--keep DIR]" ;;
esac

migrate() {
  uv run -q --project "$ROOT/tools/kwik-migrate" kwik-migrate "$@"
}

convert() { # PROJECT NAME: writes NAME-query.txt, NAME.json, NAME.diff and NAME.log
  migrate prepare query "$1" --root "$1" --diff-out "$WORK/$2-query.diff" > "$WORK/$2-query.txt"
  cp -R "$1/tests" "$WORK/$2-tests-before"
  migrate convert "$1" --format json --diff-out "$WORK/$2.diff" > "$WORK/$2.json" 2> "$WORK/$2.log" || {
    cat "$WORK/$2.log" >&2
    exit 1
  }
  grep '^functions_converted=' "$WORK/$2.log"
}

report() {
  uv run -q --project "$ROOT" python "$ROOT/scripts/self_convert_report.py" "$@"
}

copy_working_tree() { # FROM TO: the files that git knows or would add, but those that are deleted
  mkdir "$2"
  (cd "$1" && git ls-files -z --cached --others --exclude-standard | while IFS= read -r -d '' file; do
    [ ! -e "$file" ] || printf '%s\0' "$file"
  done | tar --null -T - -cf -) | tar -xf - -C "$2"
}

mkdir -p "$WORK/kwik-1.18" "$WORK/application/src/app" "$WORK/junit"
git -C "$ROOT" archive "$VERSION" | tar -xf - -C "$WORK/kwik-1.18"
cp -R "$WORK/kwik-1.18/tests" "$WORK/kwik-1.18/pyproject.toml" "$WORK/application/"
touch "$WORK/application/src/app/__init__.py"

if [ -f "$NEXT/scripts/swap_next.py" ]; then
  (cd "$NEXT" && uv run -q python scripts/swap_next.py --into "$WORK/kwik-2.0") > "$WORK/swap.log"
else
  copy_working_tree "$NEXT" "$WORK/kwik-2.0"
fi
uv sync -q --frozen --all-groups --directory "$WORK/kwik-2.0"

echo "== kwik $VERSION as the project"
convert "$WORK/kwik-1.18" project
report "$WORK/project.json"

echo "== the tests of kwik $VERSION as those of an application"
convert "$WORK/application" application

cp -R "$WORK/application/tests" "$WORK/kwik-2.0/tests-converted"

# The settings that the converted tests need are in the pyproject.toml of 2.0. `uv run` would wait for its own lock here.
run_file() {
  local name status=0
  name=$(echo "${1%.py}" | tr / .)
  .venv/bin/python -m pytest "$1" -q -n 0 --no-cov -p no:cacheprovider --junitxml="$WORK/junit/$name.xml" \
    > "$WORK/junit/$name.log" 2>&1 || status=$?
  # 1: tests failed; 2: the file cannot be imported. Without a junit file its tests would be missing from the numbers.
  if [ "$status" -gt 2 ] || [ ! -s "$WORK/junit/$name.xml" ]; then
    echo "pytest ended with $status in $1, which has no result" >&2
    tail -n 20 "$WORK/junit/$name.log" >&2
    return 1
  fi
}
export -f run_file
export WORK
cd "$WORK/kwik-2.0"
STATUS=0
find tests-converted -name 'test_*.py' | sort | xargs -P "${WORKERS:-5}" -I{} bash -c 'run_file {}' || STATUS=1
cd "$ROOT"
report "$WORK/application.json" --junit "$WORK/junit" --tests "$WORK/application-tests-before"

echo "== the CRUD modules: lines that differ between the converted ones and those of 2.0"
for file in "$WORK"/kwik-1.18/src/kwik/crud/*.py; do
  name=$(basename "$file")
  diff -u "$file" "$WORK/kwik-2.0/src/kwik/crud/$name" > "$WORK/crud-$name.diff" || [ $? -eq 1 ]
  echo "  $(sed 1,2d "$WORK/crud-$name.diff" | grep -c '^[-+]' || true) $name"
done
exit "$STATUS"
