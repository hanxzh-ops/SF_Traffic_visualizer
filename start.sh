#!/usr/bin/env bash
# Transit Visualizer launcher (macOS / Linux)
# Starts the local proxy and opens the widget as a frameless corner window.
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# --- read settings from config.json (python3 is already required by the server) ---
read HOST PORT WIN_W WIN_H CORNER MARGIN < <(python3 - <<'PY'
import json
c = json.load(open('config.json'))
s = c.get('server', {}); w = c.get('window', {})
print(s.get('host','127.0.0.1'), s.get('port',8770),
      w.get('width',440), w.get('height',600),
      w.get('corner','top-right'), w.get('margin',24))
PY
)
URL="http://$HOST:$PORT/"

# --- start server if not already running ---
if ! curl -s "${URL}api/config" >/dev/null 2>&1; then
  echo "Starting proxy on $URL ..."
  python3 server.py &
  echo $! > "$DIR/.server.pid"
fi
for i in $(seq 1 60); do curl -s "$URL" >/dev/null 2>&1 && break; sleep 0.25; done

# --- figure out screen size to place the corner window ---
SCR_W=1440; SCR_H=900
if [[ "$OSTYPE" == darwin* ]]; then
  B=$(osascript -e 'tell application "Finder" to get bounds of window of desktop' 2>/dev/null || true)
  [[ -n "$B" ]] && SCR_W=$(echo "$B" | awk -F', *' '{print $3}') && SCR_H=$(echo "$B" | awk -F', *' '{print $4}')
else
  if command -v xdotool >/dev/null 2>&1; then
    read SCR_W SCR_H < <(xdotool getdisplaygeometry 2>/dev/null || echo "1440 900")
  elif command -v xrandr >/dev/null 2>&1; then
    read SCR_W SCR_H < <(xrandr 2>/dev/null | grep -oE '[0-9]+x[0-9]+\+0\+0' | head -1 | grep -oE '^[0-9]+x[0-9]+' | tr 'x' ' ')
    [[ -z "$SCR_W" ]] && SCR_W=1440 && SCR_H=900
  fi
fi

case "$CORNER" in
  top-left)     X=$MARGIN;                         Y=$MARGIN ;;
  bottom-right) X=$((SCR_W - WIN_W - MARGIN));      Y=$((SCR_H - WIN_H - MARGIN)) ;;
  bottom-left)  X=$MARGIN;                          Y=$((SCR_H - WIN_H - MARGIN)) ;;
  *)            X=$((SCR_W - WIN_W - MARGIN));      Y=$MARGIN ;;   # top-right default
esac

# --- find a Chromium-family browser for true frameless --app windows ---
BROWSER=""
if [[ "$OSTYPE" == darwin* ]]; then
  for b in \
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser" \
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge" \
    "/Applications/Chromium.app/Contents/MacOS/Chromium"; do
    [[ -x "$b" ]] && BROWSER="$b" && break
  done
else
  for b in google-chrome google-chrome-stable chromium chromium-browser brave-browser microsoft-edge; do
    command -v "$b" >/dev/null 2>&1 && BROWSER="$(command -v $b)" && break
  done
fi

if [[ -n "$BROWSER" ]]; then
  echo "Opening widget at corner ($X,$Y) size ${WIN_W}x${WIN_H}"
  "$BROWSER" --app="$URL" \
    --window-size=$WIN_W,$WIN_H --window-position=$X,$Y \
    --user-data-dir="$DIR/.chrome-profile" \
    --disable-features=Translate --no-first-run --no-default-browser-check \
    >/dev/null 2>&1 &
else
  echo "No Chromium-family browser found; opening in default browser."
  if [[ "$OSTYPE" == darwin* ]]; then open "$URL"; else xdg-open "$URL" 2>/dev/null || true; fi
fi

echo "Running. Close the window and run ./stop.sh (or Ctrl-C the server) to quit."
