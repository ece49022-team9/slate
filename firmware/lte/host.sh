set -eu
cd "$(dirname "$0")"
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
bash upstream.sh "${NOMODEM:-../.pio/NoModem}" "$out"
src=$out/apps/cell_scan/main
sed -n '/^void scan_selftest(void)/,/^}/p' "$src/scan.c" > "$out/selftest.inc"
grep '^#define ESP_SDR_SAMPLES_MAX ' "$out/components/esp_sdr/include/esp_sdr/esp_sdr.h" > "$out/samples.h"
cc -O2 -Wall -Wextra -I"$out" -I"$src" host.c "$src/pss.c" "$src/sss.c" "$src/synth.c" -lfftw3f -lm -o "$out/check"
"$out/check" > "$out/log"
cat "$out/log"
grep -q 'selftest: 30 cells, 0 wrong; noise only: 0 phantoms of 10;' "$out/log"
c++ -std=c++17 -Wall -Wextra -Werror -I../main fallback_test.cpp -o "$out/fallback"
"$out/fallback"
