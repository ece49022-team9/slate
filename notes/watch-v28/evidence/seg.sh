#!/bin/zsh
R=/Users/sudarshan/Code/slate
W=$R/.local/sprint3/watch-v28
U=https://sudarshan-1--slate-slate-serve.us-east.modal.run
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
T=$(python3 -c "import json;print(json.load(open('$R/.local/cloud.json'))['device_token'])")
M=(env -u MODAL_TOKEN_ID -u MODAL_TOKEN_SECRET -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy MODAL_PROFILE=sudarshan-1 uv run modal)
MINUTES=${1:-10}
END=$(( $(date +%s) + MINUTES*60 ))
OUT=$W/checks.log
typeset -A seen
for a in slate slate-stt slate-tts slate-browser; do seen[$a]=$(wc -l < $W/$a.log); done
bad=0
while true; do
  now=$(date +%H:%M:%S)
  line="$now"
  for p in / /api/health /sw.js /manifest.webmanifest; do
    r=$(curl -s -o /dev/null -m 15 -w "%{http_code}:%{time_total}" $U$p)
    line="$line $p=$r"
    code=${r%%:*}; t=${r##*:}
    if [[ $p == /api/health && $code != 204 ]] || [[ $p == / && $code != 200 ]] || [[ $p == /sw.js && $code != 200 ]]; then line="$line BAD"; bad=1; fi
    if (( ${t%.*} >= 3 )); then line="$line SLOW"; bad=1; fi
  done
  w1=$(curl -s -o /dev/null -m 15 -w "%{http_code}" $U/api/warm)
  w2=$(curl -s -m 15 -H "Authorization: Bearer $T" $U/api/warm)
  line="$line warm_noauth=$w1 warm=$w2"
  [[ $w1 != 401 ]] && { line="$line BADAUTH"; bad=1; }
  [[ $w2 != '{"on":false}' ]] && { line="$line WARMSTATE"; bad=1; }
  c=$("${M[@]}" container list --json 2>/dev/null | python3 -c "
import json,sys
d=json.load(sys.stdin)
print(' '.join(sorted(f\"{x.get('app_name','?')}={x.get('container_id','?')[-6:]}\" for x in d if x.get('app_name') in ('slate','slate-stt','slate-tts','slate-browser'))))")
  line="$line | $c"
  echo "$c" | grep -q "slate=BM06ZR" || { line="$line SLATE_CONTAINER_CHANGED"; bad=1; }
  for a in slate slate-stt slate-tts slate-browser; do
    n=$(wc -l < $W/$a.log)
    new=$(sed -n "$((seen[$a]+1)),${n}p" $W/$a.log)
    seen[$a]=$n
    res=$(echo "$new" | python3 $W/analyze.py)
    hits=$(echo "$res" | rg "^(ALARM|TRACE)" | head -8)
    noise=$(echo "$res" | rg -c "^NOISE")
    slow=$(echo "$new" | rg -o "(GET|POST|PATCH|DELETE) [^ ]+ -> [0-9]+ [^(]*\(duration: [0-9.]+ s" | rg -v "/api/events|/api/device/socket" | awk '{d=$NF+0; if (d>=5) print}' | head -3)
    conn=$(echo "$new" | rg -c "connected at 16000 Hz")
    [[ -n $hits ]] && { echo "--- $now $a"; echo "$hits"; } >> $OUT.hits
    [[ -n $hits ]] && { line="$line ALARM:$a"; bad=1; }
    [[ -n $noise && $noise != 0 ]] && line="$line noise:$a=$noise"
    [[ -n $conn && $conn != 0 ]] && line="$line deviceconnect:$a=$conn"
    [[ -n $slow ]] && { echo "--- $now $a slow"; echo "$slow"; } >> $OUT.hits && line="$line SLOWLOG:$a"
  done
  echo "$line" >> $OUT
  echo "$line"
  (( bad )) && { echo "ANOMALY at $now"; exit 3; }
  (( $(date +%s) + 120 > END )) && break
  sleep 120
done
cd $R && make screenshot PORT=/dev/cu.usbmodem101 ARGS="--out $W/board-$(date +%H%M).png" 2>&1 | tail -1
tail -40 $R/.local/screenshot-serial.log | rg -v "slate.perf|slate.oled|wake.perf" | tail -15
exit 0
