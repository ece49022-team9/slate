cd /tmp/socket-refusal-4401/base
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
export PLATFORMIO_CORE_DIR=$HOME/.platformio-sock
export SLATE_QEMU=$HOME/esp/qemu-slate-o/build/qemu-system-xtensa
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401
uv run python scripts/check_cloud_link.py > $E/sim-cloud_link-base-v28.txt 2>&1; echo "base v28 cloud_link exit $?"
grep "slate.resources:" $E/sim-cloud_link-base-v28.txt | tail -1
