#!/bin/bash
# Double-click in Finder to run CyClaw's e2e workflow once on this Mac.
# It only calls the script below, which explains itself. This file can live
# anywhere (the Desktop, say); the script has to stay at this path.
script="$HOME/Github-Runners/cyclaw/start-cyclaw-runner.sh"
if [ -f "$script" ]; then
  /bin/bash "$script" "$@"
  rc=$?
else
  echo "Not found: $script"
  echo "Install it from a CyClaw clone: see macos/README.md, \"Run the e2e on your own Mac\"."
  rc=1
fi
# Keep the result on screen whatever Terminal does when a shell exits.
if { : </dev/tty; } 2>/dev/null; then
  printf '\nFinished (exit %s). Press Return to close. ' "$rc" >/dev/tty
  read -r _ </dev/tty || true
fi
exit "$rc"
