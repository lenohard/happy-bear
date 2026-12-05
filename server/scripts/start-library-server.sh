#!/bin/sh
set -eu

DATA_ROOT="${HAPPYBEAR_DATA_ROOT:-/Volumes/Mote/happy-bear-data}"
MEDIA_ROOT="${POLARBEAR_MEDIA_ROOT:-$DATA_ROOT/data/media}"
VENV_PYTHON="/Users/mathe/projects/happy-bear/server/.venv/bin/python"
UVICORN="/Users/mathe/projects/happy-bear/server/.venv/bin/uvicorn"
ERRLOG="/tmp/happybear-library-server.log"

# External volumes can appear after launchd starts at login. Probe readiness
# through Python: macOS system policy denies most system binaries (/bin/*, sh)
# write access to the USB volume when launched by launchd, while the venv
# interpreter keeps its removable-volume access.
ready() {
  "$VENV_PYTHON" - "$DATA_ROOT" "$MEDIA_ROOT" <<'PY'
import os
import sys

data_root, media_root = sys.argv[1], sys.argv[2]
try:
    os.makedirs(os.path.join(media_root, "audio"), exist_ok=True)
except OSError:
    sys.exit(1)
sys.exit(0 if os.path.isdir(data_root) and os.access(data_root, os.W_OK) else 1)
PY
}

i=0
while [ "$i" -lt 60 ]; do
  if ready 2>/dev/null; then
    exec "$UVICORN" app.library_app:app --host 127.0.0.1 --port 8082
  fi
  i=$((i + 1))
  sleep 2
done

printf '%s\n' "Data volume is unavailable or not writable: HAPPYBEAR_DATA_ROOT=$DATA_ROOT MEDIA_ROOT=$MEDIA_ROOT" \
  | tee -a "$ERRLOG" >&2
exit 1