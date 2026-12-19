# Slate LTE receiver

For the USB-powered Slate ESP32-S3-WROOM-1-N16R8 PCB with the standard Slate partition table. This replaces the voice app temporarily. It listens for LTE broadcasts. It cannot join a network or make calls. The screen stays dark. Use the USB console. Follow local reception rules.

## Install

Boot the working voice firmware once before installing. Use a fresh copy of this folder. Quit other serial monitors and the Slate dashboard. Connect just Slate over its native USB-C data port. Keep it connected until the readback passes. Use the same power arrangement as for the working demo. Do not change the board wiring or attach a battery.

Open a terminal in this folder. With uv installed, run

```sh
uv run --no-project --with esptool==5.4.0 python flash.py install
uv run --no-project --with esptool==5.4.0 python flash.py console
```

If needed, append `--port /dev/cu.usbmodem...` with the actual port to each command. On Linux use the corresponding `/dev/ttyACM...`. If the ROM does not answer, hold BOOT, tap RESET, release BOOT and retry. If already in download mode after installation, tap RESET with BOOT released.

The installer checks the chip, flash capacity, partition table, active slot and app header. It saves just the 311,296 bytes it will replace at 0x10000 in `original.backup`. Keep that file private and in place until you restore. It refuses to replace an existing backup. It writes no bootloader, partition table, Wi-Fi settings or second slot. Look for `Verified scanner`. A layout refusal means stop. Never erase the chip.

## Listen

Press Enter for `lte>`. A reset with the terminal open should print `Slate RX` and `cell_scan: ready`. Type these commands one at a time.

```text
selftest
scan
```

Expect `30 cells, 0 wrong` and `0 phantoms of 10`. Those are generated signals. A real reception is a repeated frequency and PCI in the scan table. A decoded width and port count are stronger evidence. The full scan checks about 3,000 tuning points and can take many minutes. To start smaller, use `scan 1930 1990` in the US or `scan 2110 2170` where band 1 is in use.

Take the MHz and PCI from one row. For example, if they are 2140.0 and 37, type

```text
lock 2140.0 37
```

Look for one line each second showing that PCI, relative signal in dB, SNR and a bar. Move toward a window or rotate the board. The bar follows SNR. Any key stops it. The reading is relative, not calibrated dBm. Crystal correction lasts only until reset. An empty scan can mean weak signal, an unsupported band or poor antenna response. Try a window and a full scan. Never share raw tower IDs, area codes or an unredacted log.

## Restore voice

Exit the terminal with Ctrl+] and run

```sh
uv run --no-project --with esptool==5.4.0 python flash.py restore
```

Expect `Verified original application`. Check the display, Wi-Fi connection and Hey Slate. If a USB write was interrupted, keep the folder intact, enter download mode and use `recover` instead of `restore` on the same board. This allows an incomplete scanner image. It still checks the backup, board and adjoining sector. Do not use it after installing another firmware.

## Source

This private test kit includes the modified scanner sources from [NoModem](https://github.com/jonathanmuller/NoModem/tree/c47d28d62d4e1b0a96826e987c8fd857d81acecb) under AGPL-3.0-or-later with existing third-party notices. Changes on 2026-12-19 set Slate's 16 MB layout, store calibration in RAM, stop on startup failure, fix overlapping band selection and exclude SDR transmission. Use Espressif ESP-IDF v6.1.1 with its ESP32-S3 tools. From an activated IDF shell in `source/apps/cell_scan`, run `IDF_TARGET=esp32s3 idf.py build`. Use the installer above for the supplied image only. The source build stamp and time can differ. Do not use a full flash command on a provisioned Slate.
