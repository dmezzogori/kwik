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
# The exit status says whether the script went through: 1 when it did not, as without Docker or when a test file took
# longer than LIMIT, 2 for wrong arguments. Tests that fail do not change it: most of kwik's own tests need the edits
# that the report asks for.
set -euo pipefail

VERSION=v1.18.0
LIMIT=900 # seconds for one test file; most take less than 30
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
NEXT=$(cd "${KWIK_2_0:-$ROOT}" && pwd -P)
TESTS= # the process group of the tests, while they run

fail() { # MESSAGE STATUS
  echo "kwik_self_convert: $1" >&2
  exit "$2"
}

end() {
  trap '' INT TERM HUP
  # One interrupt, and time for pytest to remove its containers, for which it needs the tree. Those of a process that is
  # killed are removed by the container that testcontainers has for that.
  [ -z "$TESTS" ] || kill -TERM "$TESTS" 2> /dev/null || true # xargs, which would start the next file
  if [ -n "$TESTS" ] && kill -INT -- "-$TESTS" 2> /dev/null; then
    echo "kwik_self_convert: waiting for the tests to remove their containers" >&2
    for _ in {1..60}; do
      kill -0 -- "-$TESTS" 2> /dev/null || break
      sleep 1
    done
    kill -KILL -- "-$TESTS" 2> /dev/null || true
  fi
  [ -n "$KEEP" ] || rm -rf -- "$WORK"
}

KEEP=
case $#:${1:-} in
  0:) WORK=$(mktemp -d) ;;
  2:--keep)
    KEEP=$2
    mkdir -p "$KEEP"
    WORK=$(cd "$KEEP" && pwd -P)
    case $WORK/ in "$NEXT"/*) fail "$WORK is inside $NEXT, which is copied there" 2 ;; esac
    [ -z "$(ls -A "$WORK")" ] || fail "$WORK is not empty" 2
    ;;
  *) fail "usage: scripts/kwik_self_convert.sh [--keep DIR]" 2 ;;
esac
trap end EXIT
docker info > /dev/null 2>&1 || fail "Docker does not answer, and the tests need it" 1
mkdir "$WORK/tmp"
export TMPDIR="$WORK/tmp"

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

copy_working_tree() { # FROM TO: the files that git knows or would add, as swap_next.py copies them
  mkdir "$2"
  (cd "$1" && git ls-files -z --cached --others --exclude-standard | while IFS= read -r -d '' file; do
    [ ! -f "$file" ] || printf '%s\0' "$file"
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

# The settings that the converted tests need are in the pyproject.toml of 2.0. `uv run` would wait for a lock here. A
# script that runs in the background ignores interrupts, and so would its tests.
run_file() {
  local name status=0
  name=$(echo "${1%.py}" | tr / .)
  .venv/bin/python -c 'import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.alarm(int(sys.argv[1]))
os.execv(sys.executable, [sys.executable, "-m", "pytest", *sys.argv[2:]])' "$LIMIT" \
    "$1" -q -n 0 --no-cov -p no:cacheprovider --junitxml="$WORK/junit/$name.xml" \
    > "$WORK/junit/$name.log" 2>&1 || status=$?
  # 1: tests failed; 2: the file cannot be imported. Without a junit file its tests would be missing from the numbers.
  if [ "$status" -le 2 ] && [ -s "$WORK/junit/$name.xml" ]; then return; fi
  tail -n 20 "$WORK/junit/$name.log" >&2
  if [ "$status" -eq 142 ]; then # 128 and SIGALRM
    echo "kwik_self_convert: $1 took longer than $LIMIT seconds" >&2
  else
    echo "kwik_self_convert: pytest ended with $status in $1, without results" >&2
  fi
  return 255 # xargs starts no other file then
}
export -f run_file
export WORK LIMIT
cd "$WORK/kwik-2.0"
find tests-converted -name 'test_*.py' | sort > "$WORK/files.txt"
set -m # a process group of their own, which Ctrl-C does not reach: `end` interrupts them, once
xargs -P "${WORKERS:-5}" -I{} bash -c 'run_file {}' < "$WORK/files.txt" &
TESTS=$!
set +m
wait "$TESTS" || fail "there are no numbers, since not every test file has results" 1
TESTS=
cd "$ROOT"
report "$WORK/application.json" --junit "$WORK/junit" --tests "$WORK/application-tests-before"

echo "== the CRUD modules: lines that differ between the converted ones and those of 2.0"
for file in "$WORK"/kwik-1.18/src/kwik/crud/*.py; do
  name=$(basename "$file")
  diff -u "$file" "$WORK/kwik-2.0/src/kwik/crud/$name" > "$WORK/crud-$name.diff" || [ $? -eq 1 ]
  echo "  $(sed 1,2d "$WORK/crud-$name.diff" | grep -c '^[-+]' || true) $name"
done
