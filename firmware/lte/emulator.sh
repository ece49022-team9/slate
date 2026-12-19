set -eu
cd "$(dirname "$0")"
out=../.pio/slate-lte-check
mkdir -p "$out"
cp -R ../.pio/slate-scan/{components,third_party} "$out/"
mkdir -p "$out/apps/cell_scan"
cp -R ../.pio/slate-scan/apps/cell_scan/{main,partitions.csv,CMakeLists.txt,sdkconfig.defaults,no_tx.cmake} "$out/apps/cell_scan/"
cp emulator.c "$out/apps/cell_scan/main/app_main.c"
cp ../main/lte.c ../.pio/slate-netif/slate_netif.inc "$out/apps/cell_scan/main/"
cd "$out/apps/cell_scan"
sed -i 's/CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y/CONFIG_ESP_CONSOLE_UART_DEFAULT=y/' ../../components/lte_netif/sdkconfig.lte
sed -i 's/#define P sdr_console_printf/#define P printf/' main/scan.c
sed -i 's/esp_netif_recv_ret_t/esp_err_t/g;s/ESP_NETIF_OPTIONAL_RETURN_CODE(result)/result/' main/slate_netif.inc
cat > main/CMakeLists.txt <<'CMAKE'
idf_component_register(SRCS "app_main.c" "lte.c" "scan.c" "pss.c" "sss.c" "synth.c" "sib1.c"
  INCLUDE_DIRS "." "../../../components/lte_netif/include" "../../../components/lte_ue/include"
  REQUIRES esp_sdr sdr_os lte_phy esp_timer esp_netif lwip esp_event)
target_include_directories(${COMPONENT_LIB} PRIVATE ../../../components/lte_phy)
set_source_files_properties(pss.c sss.c synth.c PROPERTIES COMPILE_OPTIONS "-O2;-ffast-math")
CMAKE
IDF_TARGET=esp32s3 idf.py build
cd build
esptool --chip esp32s3 merge-bin --pad-to-size 16MB -o test.bin @flash_args
timeout 60 python3 - <<'PY'
import subprocess
cmd = ["qemu-system-xtensa", "-M", "esp32s3", "-nographic", "-no-reboot",
       "-drive", "file=test.bin,if=mtd,format=raw"]
with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace") as vm:
    try:
        with open("output.log", "w") as log:
            for line in vm.stdout:
                print(line, end="", flush=True)
                log.write(line)
                if "SLATE DONE" in line:
                    break
            else:
                raise RuntimeError("ESP32-S3 did not finish")
    finally:
        vm.terminate()
PY
test "$(grep -c 'LTE refused, route unchanged' output.log)" = 3
grep '30 cells, 0 wrong; noise only: 0 phantoms of 10' output.log
