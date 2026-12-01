cd /Users/sudarshan/.blob/worktrees/slate-19cbdda6
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
export PLATFORMIO_CORE_DIR=$HOME/.platformio-sock
export SLATE_QEMU=$HOME/esp/qemu-slate-o/build/qemu-system-xtensa
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401/merged-9914278
mkdir -p $E
S=$E/verify-status.txt; echo "head $(git rev-parse --short HEAD)" > $S
uv run python scripts/check_onboarding.py > $E/sim-onboarding.txt 2>&1; echo "sim onboarding exit $?" >> $S
make check > $E/make-check.txt 2>&1; echo "make check exit $?" >> $S
node --experimental-strip-types --test web/tests/*.test.mjs > $E/web-tests.txt 2>&1; echo "web tests exit $?" >> $S
node scripts/check_perf_budget.mjs > $E/perf-budget.txt 2>&1; echo "perf budget exit $?" >> $S
cat $S
