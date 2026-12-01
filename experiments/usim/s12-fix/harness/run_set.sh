#!/bin/zsh
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
set -u
export LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8
OUT=$1
SETTLE=$2
LIMIT=$3
SET=$4
mkdir -p $OUT
cd /Users/sudarshan/.blob/worktrees/slate-e76158c7
date
while IFS='|' read -r n q e; do
  for attempt in 1 2 3; do
    if uv run python -I /tmp/fix-s12-scratch/harness/live_probe.py --url https://sudarshan-1--slate-fix-s12-slate-serve.us-east.modal.run --token-file /tmp/fix-s12-scratch/deploy/.local/slate-fix-s12.json --clip /tmp/fix-s12-scratch/clips/$n.wav --question "$q" --expect "$e" --settle $SETTLE --limit $LIMIT --out $OUT/$n.json > $OUT/$n.attempt$attempt.log 2>&1; then
      echo "$n attempt $attempt $(tail -1 $OUT/$n.attempt$attempt.log)"
      break
    else
      echo "$n attempt $attempt FAILED $(tail -1 $OUT/$n.attempt$attempt.log)"
      sleep 5
    fi
  done
  sleep 3
done < $SET
date
