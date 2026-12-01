set -u
W=$1; H=$2; TAG=$3
SH=/tmp/fix-web-ux-scratch/shots
BASE=http://127.0.0.1:8731
ab() { /Users/sudarshan/.blob/app.blob.cloud/state/agent-bin/agent-browser --session "$AGENT_BROWSER_SESSION-fix-web-ux" --pin-tab "$@"; }
shot() { ab screenshot "$SH/$TAG-$1.png" >/dev/null; echo "$TAG-$1 overflow=$(ab eval 'document.documentElement.scrollWidth - window.innerWidth')"; }
invite() { curl -s $BASE/debug/invite | python3 -c "import sys,json;print(json.load(sys.stdin)['invite'])"; }
ab set viewport $W $H >/dev/null
ab open "$BASE/" >/dev/null
ab eval "(async()=>{for(const r of await navigator.serviceWorker.getRegistrations()) await r.unregister(); for (const k of await caches.keys()) await caches.delete(k); localStorage.clear(); await fetch('/api/owner/session',{method:'DELETE',headers:{'X-Slate-Request':'1'}}); return 'reset'})()" >/dev/null
ab open about:blank >/dev/null
USED=$(invite)
ab eval "fetch('/api/owner/session',{method:'POST',headers:{'X-Slate-Request':'1','Content-Type':'application/json'},body:JSON.stringify({invite:'$USED'})}).then(r=>r.status)" >/dev/null
ab eval "fetch('/api/owner/session',{method:'DELETE',headers:{'X-Slate-Request':'1'}}).then(r=>r.status)" >/dev/null
ab eval "localStorage.clear()" >/dev/null
ab open "$BASE/#invite=$USED" >/dev/null
ab wait --text "already used" --timeout 6000 >/dev/null
echo "signin text: $(ab eval "document.querySelector('[role=alert]')?.textContent")"
shot signin-used-link
ab open "$BASE/#invite=$(invite)" >/dev/null
sleep 2
ab eval "(async()=>{const list=await (await fetch('/api/devices')).json(); for (const d of list) await fetch('/api/devices/'+d.id,{method:'DELETE',headers:{'X-Slate-Request':'1'}}); return list.length})()"
ab open "$BASE/#/" >/dev/null
ab wait --text "Set up your Slate" --timeout 8000 >/dev/null
shot home-empty
D=$(curl -s "$BASE/debug/device?name=Slate-$TAG"); ID=$(echo "$D" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])"); TOK=$(echo "$D" | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])")
(cd /Users/sudarshan/.blob/worktrees/slate-2bfbb418 && uv run python /tmp/fix-web-ux-scratch/device.py 8731 "$TOK" 600 > /tmp/fix-web-ux-scratch/dev-$TAG.log 2>&1 &)
ab wait --text "Online" --timeout 8000 >/dev/null
shot home-one-online
curl -s "$BASE/debug/approval?id=$TAG-$(date +%s)&command=Send%20an%20email%20to%20Maria%20with%20the%20lab%20notes&title=Email%20Maria%20the%20lab%20notes" >/dev/null
ab wait --text "Approve once" --timeout 6000 >/dev/null
shot home-approval
ab open "$BASE/#/device/$ID" >/dev/null
ab wait --text "Approve once" --timeout 6000 >/dev/null
shot device-approval
ab find role button click --name "Approve once" >/dev/null
ab wait --text "Approved once" --timeout 6000 >/dev/null
shot device-approved
ab open "$BASE/#/device/$ID/wifi" >/dev/null
ab wait --text "Open setup on Slate" --timeout 6000 >/dev/null
echo "solid pills: $(ab eval "[...document.querySelectorAll('.pill.solid')].map(b=>b.textContent).join(' | ')")"
echo "h1 lines: $(ab eval "(()=>{const h=document.querySelector('h1');return Math.round(h.getBoundingClientRect().height/parseFloat(getComputedStyle(h).lineHeight))+' '+h.textContent})()")"
shot change-wifi
for p in $(pgrep -f "device.py 8731 $TOK"); do kill $p; done
ab open "$BASE/#/device/$ID" >/dev/null
ab wait --text "SEEN JUST NOW" --timeout 8000 >/dev/null
shot device-offline-just-now
curl -s "$BASE/debug/fail?path=/api/devices/$ID" >/dev/null
ab open "$BASE/#/" >/dev/null
ab eval "localStorage.removeItem(Object.keys(localStorage).find(k=>k.includes('device')))" >/dev/null
ab open "$BASE/#/device/$ID" >/dev/null
ab wait --text "load this Slate" --timeout 6000 >/dev/null
shot device-500
curl -s "$BASE/debug/fail?path=/api/devices/$ID&off=1" >/dev/null
ab find role button click --name "Try again" >/dev/null
ab wait --text "Remove from your account" --timeout 6000 >/dev/null
ab open "$BASE/#/device/ffffffffffffffff" >/dev/null
ab wait --text "on your account" --timeout 6000 >/dev/null
shot device-404
ab open "$BASE/#/" >/dev/null
ab wait --text "Slate-$TAG" --timeout 6000 >/dev/null
ab find role link click --name "Slate-$TAG" >/dev/null
ab wait --text "Remove from your account" --timeout 6000 >/dev/null
ab find role button click --name "Remove from your account" >/dev/null
ab find role button click --name "Remove Slate-$TAG" >/dev/null
ab wait --text "Set up your Slate" --timeout 6000 >/dev/null
echo "home after remove: $(ab eval "document.body.innerText.replace(/\n+/g,' / ')")"
shot home-after-remove
ab open "$BASE/#/setup" >/dev/null
ab wait --text "demo Slate" --timeout 6000 >/dev/null
shot setup-connect
echo "console: $(ab console | grep -v -E 'preload|CredentialsContainer' | grep -E '\[(error|warning)\]' | grep -v 'could not load' | wc -l | tr -d ' ') unexpected warnings/errors"
ab console | grep -v -E 'preload|CredentialsContainer' | grep -E '\[(error|warning)\]' | tail -5
echo "page errors: $(ab errors | grep -v -E 'preload|CredentialsContainer' | grep -c .)"
