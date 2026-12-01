cd /Users/sudarshan/.blob/worktrees/slate-19cbdda6
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401
P="env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy"
for run in 2 3 4; do
  $P SLATE_APP=slate-socket-refusal-4401-exp-base uv run python scripts/probe_socket_refusal.py --only-round-trips --round-trips 800 --out $E/long-session-base-$run.json > $E/long-session-base-$run.txt 2>&1 &
  $P SLATE_APP=slate-socket-refusal-4401-exp uv run python scripts/probe_socket_refusal.py --only-round-trips --round-trips 800 --out $E/long-session-fixed-$run.json > $E/long-session-fixed-$run.txt 2>&1
  wait
done
for f in $E/long-session-*.txt; do echo "$(basename $f): $(tail -1 $f | cut -c1-200)"; done
