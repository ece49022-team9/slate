W=$1; H=$2; TAG=$3
ab() { /Users/sudarshan/.blob/app.blob.cloud/state/agent-bin/agent-browser --session "$AGENT_BROWSER_SESSION-fix-web-ux" --pin-tab "$@"; }
BASE=http://127.0.0.1:8731
inv() { curl -s $BASE/debug/invite | python3 -c "import sys,json;print(json.load(sys.stdin)['invite'])"; }
for i in 1 2 3 4 5 6 7 8; do curl -sf -o /dev/null $BASE/api/bootstrap && break; sleep 1; done
ab set viewport $W $H >/dev/null
ab open "$BASE/" >/dev/null
ab eval "(async()=>{for(const r of await navigator.serviceWorker.getRegistrations()) await r.unregister(); for (const k of await caches.keys()) await caches.delete(k); localStorage.clear(); return 'reset'})()" >/dev/null
USED=$(inv)
ab open "$BASE/#invite=$(inv)" >/dev/null
ab wait --text "Set up your Slate" --timeout 6000 >/dev/null
ab eval "fetch('/api/owner/session',{method:'POST',headers:{'X-Slate-Request':'1','Content-Type':'application/json'},body:JSON.stringify({invite:'$USED'})}).then(r=>r.status)" >/dev/null
ab eval "fetch('/api/owner/session',{method:'DELETE',headers:{'X-Slate-Request':'1'}}).then(r=>r.status)" >/dev/null
ab eval "location.hash='#invite=$USED'" >/dev/null
ab wait --text "already used" --timeout 6000
echo "in-tab alert: $(ab eval "document.querySelector('[role=alert]')?.textContent")"
ab screenshot /tmp/fix-web-ux-scratch/shots/$TAG-signin-used-link.png >/dev/null
echo "overflow=$(ab eval 'document.documentElement.scrollWidth - window.innerWidth')"
ab open about:blank >/dev/null
ab open "$BASE/#invite=$USED" >/dev/null
ab wait --text "already used" --timeout 6000
echo "fresh-load alert: $(ab eval "document.querySelector('[role=alert]')?.textContent")"
