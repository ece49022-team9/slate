set -eu
cd "$(dirname "$0")"
rx=../.pio/slate-scan
app=$rx/apps/cell_scan
board=../.pio/build/slate-s3-pcb
kit=$1
mkdir "$kit"
cmp "$board/partitions.bin" "$app/build/partition_table/partition-table.bin"
cp "$board/partitions.bin" "$app/build/cell_scan.bin" flash.py SCANNER.md "$kit/"
src=$kit/source
mkdir -p "$src/apps/cell_scan" "$src/components/lte_netif" "$src/third_party"
cp "$rx/LICENSE" "$kit/"
cp "$rx/apps"/{lab_shell.c,lab_shell.h,build_stamp.cmake} "$src/apps/"
cp -R "$app"/{main,partitions.csv,CMakeLists.txt,sdkconfig.defaults,no_tx.cmake} "$src/apps/cell_scan/"
cp -R "$rx/components"/{esp_sdr,board_xtal,lte_phy,sdr_os} "$src/components/"
rm "$src/components/esp_sdr/src/esp_sdr_tx.c"
cp "$rx/components/lte_netif/sdkconfig.lte" "$src/components/lte_netif/"
cp -R "$rx/third_party"/{README.md,esp-dsp,esp-sdr,srsran} "$src/third_party/"
(cd "$kit" && sha256sum cell_scan.bin partitions.bin > SHA256SUMS)
python3 verify.py "$kit" "$board/firmware.factory.bin"
