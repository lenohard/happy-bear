#!/bin/sh
set -eu

DATA_ROOT="${HAPPYBEAR_DATA_ROOT:-/Volumes/Mote/happy-bear-data}"
VENV_PYTHON="/Users/mathe/projects/happy-bear/server/.venv/bin/python"
UVICORN="/Users/mathe/projects/happy-bear/server/.venv/bin/uvicorn"
ERRLOG="/tmp/happybear-remote-jobs.log"

# Runtime data (job storage, logs) lives on an external volume that can appear
# after launchd starts at login. Probe readiness through Python: macOS system
# policy denies most system binaries (/bin/*, sh) write access to the USB volume
# when launched by launchd, while the venv interpreter keeps its access.
# Never fall back to writing inside the repository.
ready() {
  "$VENV_PYTHON" - "$DATA_ROOT" <<'PY'
import os
import sys

data_root = sys.argv[1]
sys.exit(0 if os.path.isdir(data_root) and os.access(data_root, os.W_OK) else 1)
PY
}

i=0
while [ "$i" -lt 60 ]; do
  if ready 2>/dev/null; then
    exec "$UVICORN" app.main:app --host 0.0.0.0 --port 8081
  fi
  i=$((i + 1))
  sleep 2
done

printf '%s\n' "Data volume is unavailable or not writable: HAPPYBEAR_DATA_ROOT=$DATA_ROOT" \
  | tee -a "$ERRLOG" >&2
exit 1