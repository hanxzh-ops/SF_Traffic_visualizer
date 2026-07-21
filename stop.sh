#!/usr/bin/env bash
# Stop the Transit Visualizer proxy.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$DIR/.server.pid" ]]; then
  PID=$(cat "$DIR/.server.pid")
  kill "$PID" 2>/dev/null && echo "Stopped proxy (pid $PID)." || echo "Proxy not running."
  rm -f "$DIR/.server.pid"
else
  pkill -f "server.py" 2>/dev/null && echo "Stopped proxy." || echo "No proxy found."
fi
