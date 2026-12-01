set -u
cd /Users/sudarshan/.blob/worktrees/slate-19cbdda6
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
export PLATFORMIO_CORE_DIR=$HOME/.platformio-sock
export SLATE_QEMU=$HOME/esp/qemu-slate-o/build/qemu-system-xtensa
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401
uv run python scripts/check_onboarding.py > $E/sim-onboarding.txt 2>&1; echo "onboarding exit $?" > $E/verify-status.txt
make sim-check > $E/sim-check.txt 2>&1; echo "sim-check exit $?" >> $E/verify-status.txt
make sim-tft-check > $E/sim-tft-check.txt 2>&1; echo "sim-tft-check exit $?" >> $E/verify-status.txt
make check > $E/make-check.txt 2>&1; echo "make check exit $?" >> $E/verify-status.txt
cat $E/verify-status.txt
