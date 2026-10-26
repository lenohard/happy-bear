#!/bin/sh
set -eu

MEDIA_ROOT="${POLARBEAR_MEDIA_ROOT:-/Users/mathe/projects/happy-bear/server/data/media}"
UVICORN="/Users/mathe/projects/happy-bear/server/.venv/bin/uvicorn"

# External volumes can appear after launchd starts at login. Wait for a writable
# mount instead of letting the API start with a broken media root.
i=0
while [ "$i" -lt 60 ]; do
  if [ -d "$(dirname "$MEDIA_ROOT")" ] && mkdir -p "$MEDIA_ROOT/audio" 2>/dev/null && [ -w "$MEDIA_ROOT" ]; then
    exec "$UVICORN" app.library_app:app --host 127.0.0.1 --port 8082
  fi
  i=$((i + 1))
  sleep 2
done

printf '%s\n' "Media volume is unavailable or not writable: $MEDIA_ROOT" >&2
exit 1
