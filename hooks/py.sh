#!/bin/sh
# Runs a script with the first interpreter that really is Python 3.10+.
# `python3` on Windows is often a Store stub that runs nothing, and macOS has no `python`,
# so no single name works everywhere. Stdin is left for the script: a hook's payload arrives on it.
for py in python python3 py; do
  if "$py" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    exec "$py" "$@"
  fi
done
echo "bits: no Python 3.10+ found (tried python, python3, py)" >&2
exit 1
