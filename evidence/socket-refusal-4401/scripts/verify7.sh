cd /Users/sudarshan/.blob/worktrees/slate-19cbdda6
export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH
export PLATFORMIO_CORE_DIR=$HOME/.platformio-sock
export SLATE_QEMU=$HOME/esp/qemu-slate-o/build/qemu-system-xtensa
E=/Users/sudarshan/Code/slate/.local/sprint3/fixes/socket-refusal-4401/merged-9914278
S=$E/verify-final-status.txt; echo "head $(git rev-parse --short HEAD)" > $S
make check > $E/make-check-final.txt 2>&1; echo "make check exit $?" >> $S
cat $S
