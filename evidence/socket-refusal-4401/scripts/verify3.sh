cd /Users/sudarshan/.blob/worktrees/slate-19cbdda6
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
export PLATFORMIO_CORE_DIR=$HOME/.platformio-sock
export SLATE_QEMU=$HOME/esp/qemu-slate-o/build/qemu-system-xtensa
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401
S=$E/verify3-status.txt; : > $S
for check in onboarding cloud_link mic display device resources ble_setup speaker breadboard; do
  uv run python scripts/check_$check.py > $E/sim-$check.txt 2>&1; echo "sim $check exit $?" >> $S
done
make sim-tft-check > $E/sim-tft-check.txt 2>&1; echo "sim-tft-check exit $?" >> $S
cat $S
