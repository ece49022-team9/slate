set -eu
cd "$(dirname "$0")"
idf.py --version | grep -F 'ESP-IDF v6.1.1'
out=../.pio/slate-scan
mkdir -p "$out"
bash upstream.sh "${NOMODEM:-../.pio/NoModem}" "$out"
cp bands.inc "$out/apps/cell_scan/main/bands.inc"
cp calibration.c "$out/components/board_xtal/board_xtal.c"
cp ../partitions-s3.csv "$out/apps/cell_scan/partitions.csv"
cd "$out"
python3 - <<'PY'
from pathlib import Path

def change(name, old, new):
    path = Path(name)
    source = path.read_text()
    if source.count(old) != 1:
        raise ValueError(name)
    path.write_text(source.replace(old, new))

radio = "components/esp_sdr/"
change(radio + "CMakeLists.txt", ' "src/esp_sdr_tx.c"', "")
path = Path(radio + "src/esp_sdr.c")
source = path.read_text()
path.write_text(source[:source.index("int esp_sdr_tx_loop_begin_on")] +
                source[source.index("int esp_sdr_set_freq_corr_ppb"):])
path = Path(radio + "src/esp_sdr_rx.c")
path.write_text(path.read_text().split("/* TX baseband")[0])
change("components/lte_netif/sdkconfig.lte", "CONFIG_ESPTOOLPY_FLASHSIZE_4MB=y",
       "CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y")
main = "apps/cell_scan/main/"
app = main + "app_main.c"
change(app, "cell_scan %s idf", "Slate RX c47d28d RAM calibration %s idf")
change(app, 'if (rc != 0) P("cell_scan: start failed (%d)\\n", rc);',
       'if (rc != 0) { P("cell_scan: start failed (%d)\\n", rc); vTaskDelete(NULL); return; }')
change(main + "scan.c", "int scan_band(", '#include "bands.inc"\n\nint scan_band(')
change(main + "scan.h", "int scan_band(", "bool scan_range(int band, int32_t *range);\nint scan_band(")
source = Path(app).read_text()
change(app, source[source.index("r[0][0] = r[0][1] = 0;"):source.index("if (!r[0][0]) {") + len("if (!r[0][0]) {")],
       "if (!scan_range(band, r[0])) {")
PY
cd apps/cell_scan
IDF_TARGET=esp32s3 idf.py -DSDKCONFIG="$PWD/build/sdkconfig" build size
grep -qx 'CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y' build/sdkconfig
grep -qx 'CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y' build/sdkconfig
if grep -E '/(esp_sdr_tx.c|lte_ue/|lte_netif.c|phy10/|lte20/)' build/compile_commands.json; then exit 1; fi
find build/esp-idf/esp_sdr -name '*.obj' -exec xtensa-esp-elf-nm {} + > build/driver.txt
xtensa-esp-elf-nm build/cell_scan.elf > build/linked.txt
grep -w scan_lock build/linked.txt
grep -w scan_selftest build/linked.txt
if grep -E ' (esp_sdr_(tx_|dac_)|lte_netif_|lte_ue_|s3_softsim_|nvs_flash_erase)' build/{driver,linked}.txt; then exit 1; fi
sha256sum build/cell_scan.bin
