export PATH="/Users/sudarshan/.blob/app.blob.cloud/state/agent-bin:$PATH"
while IFS=$'\t' read -r id kind voice a b; do
  [ -f "$id-a.mp3" ] || blob media speech "$a" --voice "$voice" --output "$id-a.mp3"
  if [ -n "$b" ]; then [ -f "$id-b.mp3" ] || blob media speech "$b" --voice "$voice" --output "$id-b.mp3"; fi
done < clips.tsv
echo done
