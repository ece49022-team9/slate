import copy
import unittest

from slate.board import BOARD, check, check_pcb, header, load, pcb_gpio_nets


class BoardTests(unittest.TestCase):
    def setUp(self):
        board, self.parts = load(BOARD.with_name("board-prototype.toml"))
        self.board = copy.deepcopy(board)
        self.oled = self.board["device"]["oled"]
        self.mic = self.board["device"]["mic"]

    def errors(self):
        problems = check(self.board, self.parts)
        return sorted(p.message for p in problems if p.level == "error")

    def test_current_breadboard_has_no_errors(self):
        self.assertEqual(self.errors(), [])

    def test_input_only_pin_cannot_drive_mic_clock(self):
        self.mic["pins"]["clk"] = 39
        self.assertIn("clk on GPIO39: input-only pin cannot drive clk", self.errors())

    def test_wrover_psram_takes_oled_control_pins(self):
        self.board["mcu"] = "esp32-wrover-e"
        self.assertEqual(
            self.errors(),
            [
                "dc on GPIO16: reserved for PSRAM",
                "dc on GPIO16: reserved for PSRAM",
                "reset on GPIO17: reserved for PSRAM",
                "reset on GPIO17: reserved for PSRAM",
            ],
        )

    def test_s3_rejects_pins_it_does_not_have(self):
        self.board["mcu"] = "esp32-s3-devkitc-1"
        self.assertEqual(
            self.errors(),
            [
                "chg_stat on GPIO34: ESP32-S3-DevKitC-1 has no GPIO34",
                "clk on GPIO26: ESP32-S3-DevKitC-1 has no GPIO26",
                "data on GPIO23: ESP32-S3-DevKitC-1 has no GPIO23",
                "data on GPIO23: ESP32-S3-DevKitC-1 has no GPIO23",
                "din on GPIO27: ESP32-S3-DevKitC-1 has no GPIO27",
                "lrclk on GPIO25: ESP32-S3-DevKitC-1 has no GPIO25",
                "scl on GPIO22: ESP32-S3-DevKitC-1 has no GPIO22",
            ],
        )

    def test_shared_pin_is_rejected(self):
        self.mic["pins"]["clk"] = 18
        self.assertEqual(self.errors(), ["clk on GPIO18: already used by oled.clk"])

    def test_speaker_clock_cannot_share_mic_clock(self):
        self.board["device"]["speaker"]["pins"]["bclk"] = 26
        self.assertEqual(self.errors(), ["bclk on GPIO26: already used by mic.clk"])

    def test_pdm_clock_must_fit_the_mic(self):
        self.mic["sample_hz"] = 8000
        self.assertEqual(
            self.errors(),
            ["PDM clock 0.512 MHz is outside the mic's 1-3.25 MHz range"],
        )

    def test_long_wires_warn_about_ringing(self):
        self.oled["wire_cm"] = 20
        warnings = [p.message for p in check(self.board, self.parts)]
        self.assertTrue(any("may ring" in message for message in warnings))

    def test_power_conflict_is_rejected_when_enabled(self):
        self.board["device"]["power"]["enabled"] = True
        self.board["device"]["power"]["pins"]["sense"] = 14
        self.assertEqual(
            self.errors(), ["sense on GPIO14: already used by speaker.bclk"]
        )

    def test_power_hold_requires_output(self):
        self.board["device"]["power"]["pins"]["hold"] = 35
        self.assertIn("hold on GPIO35: input-only pin cannot drive hold", self.errors())

    def test_final_prototype_power_pins(self):
        self.assertEqual(
            self.board["device"]["power"]["pins"],
            {
                "hold": 13,
                "sense": 15,
                "fg_alrt": 35,
                "chg_stat": 34,
                "pgood": 39,
            },
        )
        self.assertEqual(self.board["device"]["power"]["i2c"], {"sda": 21, "scl": 22})
        self.board["device"]["power"]["enabled"] = True
        self.assertEqual(self.errors(), [])

    def test_i2c_cannot_use_flash_pins_on_prototype(self):
        self.board["device"]["power"]["i2c"]["sda"] = 8
        self.assertIn("sda on GPIO8: reserved for SPI flash", self.errors())

    def test_power_disabled_by_default(self):
        self.assertFalse(self.board["device"]["power"]["enabled"])
        self.assertEqual(
            header(self.board, self.parts).count("#define POWER_ENABLED 0"), 1
        )
        self.board["device"]["power"]["enabled"] = True
        self.assertEqual(
            header(self.board, self.parts).count("#define POWER_ENABLED 1"), 1
        )

    def test_power_conflict_is_rejected_when_disabled(self):
        self.board["device"]["power"]["pins"]["sense"] = 14
        self.assertEqual(
            self.errors(), ["sense on GPIO14: already used by speaker.bclk"]
        )

    def test_generated_header_matches_prototype_pins(self):
        generated = header(self.board, self.parts)
        power = self.board["device"]["power"]
        for pin, gpio in (power["pins"] | power["i2c"]).items():
            self.assertIn(f"constexpr int POWER_{pin.upper()} = {gpio};", generated)


class S3BoardTests(unittest.TestCase):
    def setUp(self):
        self.board, self.parts = load()

    def errors(self):
        return [p for p in check(self.board, self.parts) if p.level == "error"]

    def test_final_map(self):
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.board["device"]["mic"]["pins"], {"clk": 4, "data": 5})
        self.assertEqual(
            self.board["device"]["speaker"]["pins"],
            {"bclk": 6, "lrclk": 17, "din": 15, "sd": 16},
        )

    def test_inaccessible_pins(self):
        for pin in [*range(22, 38), 49]:
            with self.subTest(pin=pin):
                self.board["device"]["mic"]["pins"]["clk"] = pin
                self.assertTrue(self.errors())

    def test_console_pins_cannot_be_repurposed(self):
        for pin in [19, 20, 43, 44]:
            self.board["device"]["mic"]["pins"]["clk"] = pin
            self.assertTrue(self.errors())

    def test_shared_spi_and_i2c(self):
        self.board["device"]["second_oled"] = copy.deepcopy(
            self.board["device"]["oled"]
        )
        self.board["device"]["second_oled"]["pins"].update(cs=38, dc=39, reset=45)
        self.assertEqual(self.errors(), [])
        self.board["device"]["haptics"] = {
            "part": "drv2605",
            "pins": {"sda": 8, "scl": 9},
            "bus": "i2c0",
        }
        self.assertEqual(self.errors(), [])
        self.board["device"]["second_oled"]["pins"]["cs"] = 10
        self.assertTrue(self.errors())

    def test_tft_is_portrait_and_flips_only_by_half_turns(self):
        tft = self.board["device"]["tft"]
        self.assertIn(
            "constexpr unsigned TFT_ROTATION = 0;", header(self.board, self.parts)
        )
        tft["rotation"] = 2
        self.assertEqual(self.errors(), [])
        self.assertIn(
            "constexpr unsigned TFT_ROTATION = 2;", header(self.board, self.parts)
        )
        tft["rotation"] = 1
        self.assertEqual(
            [p.message for p in self.errors()],
            ["rotation 1 is landscape; the enclosure is portrait, so use 0 or 2"],
        )

    def test_tft_replaces_oled_on_the_same_pins(self):
        tft = self.board["device"]["tft"]
        self.assertEqual(tft["pins"], self.board["device"]["oled"]["pins"])
        self.assertEqual(self.errors(), [])
        self.assertIn(
            "constexpr int TFT_BACKLIGHT = -1;", header(self.board, self.parts)
        )
        tft["pins"]["backlight"] = 38
        self.assertIn(
            "constexpr int TFT_BACKLIGHT = 38;", header(self.board, self.parts)
        )
        tft["pins"]["dc"] = 4
        self.assertEqual(
            [p.message for p in self.errors()], ["clk on GPIO4: already used by tft.dc"]
        )
        del tft["replaces"]
        tft["pins"]["dc"] = 14
        self.assertTrue(self.errors())

    def test_tft_on_another_bus_cannot_hide_behind_the_oled(self):
        devices = self.board["device"]
        second = copy.deepcopy(devices["oled"])
        second["pins"].update(cs=38, dc=39, reset=45)
        self.board["device"] = {"second_oled": second} | devices
        self.assertEqual(self.errors(), [])
        devices["tft"]["bus"] = "spi3"
        self.assertEqual(
            sorted(p.message for p in self.errors()),
            [
                "clk on GPIO12: already used by second_oled.clk",
                "data on GPIO11: already used by second_oled.data",
            ],
        )


PCB_NETS = {
    ("tft", "clk"): "/SPI_CLK",
    ("tft", "data"): "/SPI_MOSI",
    ("tft", "cs"): "/OLED_CS",
    ("tft", "dc"): "/OLED_DC",
    ("tft", "reset"): "/OLED_RST",
    ("mic", "clk"): "Net-(U2-IO4)",
    ("mic", "data"): "/PDM_DATA",
    ("speaker", "bclk"): "/I2S_BCLK",
    ("speaker", "lrclk"): "/I2S_LRCLK",
    ("speaker", "din"): "/I2S_DOUT",
    ("speaker", "sd"): "/AMP_SD",
    ("power", "hold"): "/PWR_HOLD",
    ("power", "sense"): "/PWR_SENSE",
    ("power", "fg_alrt"): "/FG_ALRT",
    ("power", "chg_stat"): "/CHG_STAT",
    ("power", "pgood"): "/PGOOD",
    ("power", "sda"): "/SDA",
    ("power", "scl"): "/SCL",
    ("led", "status"): "Net-(U2-IO48)",
    ("future", "haptics_en"): "/HAPTICS_EN",
    ("future", "miso_sd"): "/MISO_SD",
    ("future", "sdcs"): "/SDCS",
    ("future", "sdcd"): "/SDCD",
    ("console", "usb_dm"): "/USB_DM",
    ("console", "usb_dp"): "/USB_DP",
    ("console", "uart_tx"): "/TX",
    ("console", "uart_rx"): "/RX",
    ("console", "boot"): "/BOOT",
}


class PcbTests(unittest.TestCase):
    def setUp(self):
        self.board, self.parts = load()
        self.nets = pcb_gpio_nets()

    def test_every_signal_sits_on_its_schematic_net(self):
        seen = set()
        for name, device in self.board["device"].items():
            for pin, gpio in (device["pins"] | device.get("i2c", {})).items():
                if name == "oled":
                    continue
                with self.subTest(signal=f"{name}.{pin}"):
                    self.assertEqual(self.nets[gpio], PCB_NETS[(name, pin)])
                seen.add((name, pin))
        self.assertEqual(seen, set(PCB_NETS))

    def test_oled_and_tft_share_the_display_header(self):
        devices = self.board["device"]
        self.assertEqual(devices["oled"]["pins"], devices["tft"]["pins"])
        self.assertNotIn("backlight", devices["tft"]["pins"])

    def test_final_board_matches_the_pcb(self):
        self.assertEqual(check_pcb(self.board, self.nets), [])

    def test_unmapped_routed_gpio_is_an_error(self):
        del self.board["device"]["led"]
        self.assertEqual(
            [p.message for p in check_pcb(self.board, self.nets)],
            ["GPIO48 is routed to Net-(U2-IO48) but not mapped"],
        )

    def test_unrouted_gpio_is_an_error(self):
        self.board["device"]["led"]["pins"]["status"] = 38
        self.assertEqual(
            sorted(p.message for p in check_pcb(self.board, self.nets)),
            [
                "GPIO48 is routed to Net-(U2-IO48) but not mapped",
                "status on GPIO38: not routed on the PCB",
            ],
        )

    def test_amp_shutdown_pin_is_driven_on_the_pcb(self):
        generated = header(self.board, self.parts)
        self.assertIn("constexpr bool SPEAKER_SD_DRIVE = true;", generated)
        self.assertIn("constexpr int LED_STATUS = 48;", generated)
        self.assertNotIn("constexpr bool POWER_ENABLED", generated)

    def test_missing_module_footprint_is_an_error(self):
        self.assertEqual(
            [p.message for p in check_pcb(self.board, {})],
            ["the PCB has no RF_Module:ESP32-S3-WROOM-1 footprint to check"],
        )
