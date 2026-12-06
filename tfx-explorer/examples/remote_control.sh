#!/usr/bin/env bash
# Drive a RUNNING explorer from any shell script, cron job or second terminal.
# Start an explorer first (in another terminal):   tfx ~/Downloads
# Then run this script. Everything it does happens live in that window.
#
#   TFX="python3 -m tfx" ./remote_control.sh          # if tfx is not on your PATH
set -u
TFX=${TFX:-tfx}

$TFX ctl --list || { echo "start an explorer first: tfx"; exit 1; }

$TFX ctl sort mtime --reverse
$TFX ctl select '*.log'                              # prints how many entries matched
count=$($TFX ctl --state | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["selected"]))')
echo "selected $count log file(s)"

if [ "$count" -gt 0 ]; then
  # several statements in one request; ';' or newlines separate them
  $TFX ctl -e 'mkdir old-logs; cut; paste old-logs; select_none'
fi

# commands that fail return a non-zero exit status, so shell logic just works
if ! $TFX ctl -e 'assert exists old-logs'; then
  echo "old-logs missing (exit status $?)"
fi

# run a whole script file in the live explorer, or skip the highlight pauses with --no-live
$TFX ctl --no-live shell 'ls | wc -l'
$TFX ctl echo "remote control finished"
