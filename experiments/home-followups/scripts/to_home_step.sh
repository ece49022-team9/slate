S="--session $AGENT_BROWSER_SESSION-homefix --pin-tab"
ref() { agent-browser $S snapshot -i | grep -F "$1" | head -1 | sed -E 's/.*ref=(e[0-9]+).*/@\1/'; }
agent-browser $S click "$(ref 'Try it with a demo Slate')" >/dev/null
agent-browser $S wait --text "Far Away" --timeout 20000 >/dev/null
agent-browser $S click "$(ref 'Signal 4 of 4 Home')" >/dev/null
agent-browser $S fill "$(ref 'textbox "Password"')" "correct horse" >/dev/null
agent-browser $S click "$(ref 'Join Home')" >/dev/null
agent-browser $S wait --text "live?" --timeout 40000 >/dev/null
agent-browser $S wait 3000 >/dev/null
agent-browser $S snapshot -i
