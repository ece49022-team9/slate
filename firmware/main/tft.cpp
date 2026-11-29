#include <Arduino.h>
#include <atomic>
#include <Adafruit_ST7789.h>
#include <Preferences.h>
#include <SPI.h>
#include "board.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "display.h"
#include "oled.h"
#include "perf.h"

namespace {
struct Pins {
  int8_t clk;
  int8_t data;
  int8_t cs;
  int8_t dc;
  int8_t reset;
  int8_t backlight;
  bool operator==(const Pins&) const = default;
};

struct SavedPins {
  Pins built_in;
  Pins chosen;
};

class Panel : public Adafruit_ST7789 {
 public:
  using Adafruit_ST7789::Adafruit_ST7789;
  void begin(uint32_t) override { Adafruit_ST77xx::begin(TFT_SPI_HZ); }
};

constexpr Pins built_in{TFT_CLK, TFT_DATA, TFT_CS, TFT_DC, TFT_RESET, TFT_BACKLIGHT};
constexpr uint8_t ROTATION = 1;
constexpr uint32_t CLOCKS[] = {TFT_SPI_HZ, 16000000, 8000000, 40000000};
constexpr char STORE[] = "slate-tft";
}

static Panel* panel;
static Pins pins = built_in;
static bool saved = false;
static uint16_t* pixels;
static uint16_t line[DISPLAY_WIDTH];
static std::atomic<bool> stop_requested{false};
static std::atomic<bool> stopped{false};
static std::atomic<bool> pattern_toggled{false};
static std::atomic<bool> clock_stepped{false};

static bool usable(int pin) {
  constexpr int taken[] = {MIC_CLK,        MIC_DATA,        SPEAKER_BCLK,    SPEAKER_LRCLK,
                           SPEAKER_DIN,    SPEAKER_SD,      POWER_HOLD,      POWER_SENSE,
                           POWER_FG_ALRT,  POWER_CHG_STAT,  POWER_PGOOD,     POWER_SDA,
                           POWER_SCL,      CONSOLE_USB_DM,  CONSOLE_USB_DP,  CONSOLE_UART_TX,
                           CONSOLE_UART_RX, CONSOLE_BOOT,   3,               45,
                           46};
  if (pin < 1 || pin > 48 || (pin > 21 && pin < 38)) return false;
  for (int used : taken) {
    if (pin == used) return false;
  }
  return true;
}

static bool valid(const Pins& candidate) {
  const int8_t list[] = {candidate.clk, candidate.data, candidate.cs,
                         candidate.dc,  candidate.reset, candidate.backlight};
  for (unsigned i = 0; i < 6; ++i) {
    if (i == 5 && list[i] == -1) continue;
    if (!usable(list[i])) return false;
    for (unsigned j = 0; j < i; ++j) {
      if (list[i] == list[j]) return false;
    }
  }
  return true;
}

static void print_pins(const char* prefix, const Pins& shown) {
  Serial.printf("%s SCK=%d MOSI=%d CS=%d DC=%d RESET=%d BACKLIGHT=", prefix, shown.clk,
                shown.data, shown.cs, shown.dc, shown.reset);
  if (shown.backlight < 0) Serial.println("not wired");
  else Serial.println(shown.backlight);
}

static void load_pins() {
  Preferences store;
  if (!store.begin(STORE, false)) return;
  SavedPins stored;
  bool found = store.getBytesLength("pins") == sizeof(stored) &&
               store.getBytes("pins", &stored, sizeof(stored)) == sizeof(stored);
  store.end();
  if (!found) return;
  if (!(stored.built_in == built_in)) {
    Serial.println("slate.display: ignoring saved TFT pins made for an older board.h");
    return;
  }
  if (!valid(stored.chosen)) {
    Serial.println("slate.display: ERROR saved TFT pins are invalid; using board.h");
    return;
  }
  pins = stored.chosen;
  saved = true;
}

static void push(const DisplayRect& area) {
  panel->startWrite();
  panel->setAddrWindow(area.x, area.y, area.width, area.height);
  for (unsigned row = 0; row < area.height; ++row) {
    memcpy(line, pixels + (area.y + row) * DISPLAY_WIDTH + area.x, area.width * 2);
    panel->writePixels(line, area.width);
  }
  panel->endWrite();
}

static void label(int16_t x, int16_t y, const char* text, uint16_t color, uint16_t back) {
  panel->setTextSize(2);
  panel->setTextColor(color, back);
  panel->setCursor(x, y);
  panel->print(text);
}

static void draw_pattern(uint32_t clock) {
  constexpr uint16_t colors[] = {ST77XX_RED, ST77XX_GREEN, ST77XX_BLUE, ST77XX_WHITE};
  constexpr uint16_t inks[] = {ST77XX_WHITE, ST77XX_BLACK, ST77XX_WHITE, ST77XX_BLACK};
  constexpr const char* names[] = {"RED", "GREEN", "BLUE", "WHITE"};
  const int16_t width = panel->width();
  const int16_t height = panel->height();
  const int16_t bar = (width - 16) / 4;
  panel->fillScreen(ST77XX_BLACK);
  for (int i = 0; i < 4; ++i) {
    int16_t left = 8 + i * bar;
    panel->fillRect(left, 26, bar, 112, colors[i]);
    int16_t text_width = int16_t(strlen(names[i]) * 12 - 2);
    label(left + (bar - text_width) / 2, 74, names[i], inks[i], colors[i]);
  }
  panel->drawRect(0, 0, width, height, ST77XX_WHITE);
  label(4, 4, "TL", ST77XX_WHITE, ST77XX_BLACK);
  label(width - 26, 4, "TR", ST77XX_WHITE, ST77XX_BLACK);
  label(4, height - 19, "BL", ST77XX_WHITE, ST77XX_BLACK);
  label(width - 26, height - 19, "BR", ST77XX_WHITE, ST77XX_BLACK);
  char text[32];
  snprintf(text, sizeof(text), "ST7789 %dx%d", width, height);
  label((width - int16_t(strlen(text)) * 12) / 2, 148, text, ST77XX_YELLOW, ST77XX_BLACK);
  snprintf(text, sizeof(text), "SPI %.2f MHZ ROT %u", clock / 1e6f, ROTATION);
  label((width - int16_t(strlen(text)) * 12) / 2, 172, text, ST77XX_CYAN, ST77XX_BLACK);
  constexpr char hint[] = "b: back to the orb   k: next SPI clock";
  panel->setTextSize(1);
  panel->setTextColor(ST77XX_WHITE, ST77XX_BLACK);
  panel->setCursor((width - int16_t(strlen(hint)) * 6) / 2, 204);
  panel->print(hint);
}

static void report_clock(uint32_t clock) {
  Serial.printf("slate.display: SPI clock %.2f MHz\n", clock / 1e6f);
}

static void draw(void*) {
  constexpr TickType_t frame_ticks = pdMS_TO_TICKS(30) > 0 ? pdMS_TO_TICKS(30) : 1;
  constexpr TickType_t period_ticks =
      pdMS_TO_TICKS(1000 / TFT_FRAME_HZ) > 0 ? pdMS_TO_TICKS(1000 / TFT_FRAME_HZ) : 1;
  static_assert(DISPLAY_ORB_PIXELS * 16ull * TFT_FRAME_HZ * 100 <= TFT_SPI_HZ * 85ull,
                "TFT_FRAME_HZ needs more than 85% of the SPI bandwidth for the orb at TFT_SPI_HZ");
  TickType_t next_frame = xTaskGetTickCount();
  uint32_t report_started = millis();
  uint32_t frames = 0;
  unsigned clock_index = 0;
  bool full = true;
  bool pattern = false;
  DisplayRect changed[2];
  while (!stop_requested.load()) {
    if (pattern_toggled.exchange(false)) {
      pattern = !pattern;
      if (pattern) draw_pattern(CLOCKS[clock_index]);
      full = !pattern;
      Serial.println(pattern ? "slate.display: color bars on; press b to go back to the orb"
                             : "slate.display: color bars off");
    }
    if (clock_stepped.exchange(false)) {
      clock_index = (clock_index + 1) % (sizeof(CLOCKS) / sizeof(CLOCKS[0]));
      panel->setSPISpeed(CLOCKS[clock_index]);
      report_clock(CLOCKS[clock_index]);
      if (pattern) draw_pattern(CLOCKS[clock_index]);
      else full = true;
    }
    if (!pattern) {
      uint32_t frame = xTaskGetTickCount() / frame_ticks;
      int64_t started = esp_timer_get_time();
      unsigned count = display_render(display_get_state(), frame, pixels, full, changed);
      full = false;
      int64_t rendered = esp_timer_get_time();
      for (unsigned i = 0; i < count; ++i) push(changed[i]);
      perf_time(PerfTimer::RENDER, uint32_t(rendered - started));
      perf_time(PerfTimer::SPI, uint32_t(esp_timer_get_time() - rendered));
      ++frames;
    }
    perf_stack(PerfTask::OLED);
    uint32_t elapsed = millis() - report_started;
    if (elapsed >= 2000) {
      Serial.printf("slate.oled: %lu frames in %lu ms (%.1f fps)\n",
                    static_cast<unsigned long>(frames),
                    static_cast<unsigned long>(elapsed),
                    frames * 1000.0f / elapsed);
      perf_report();
      report_started = millis();
      frames = 0;
    }
    const TickType_t now = xTaskGetTickCount();
    next_frame += period_ticks;
    if (int32_t(next_frame - now) < 1) next_frame = now + 1;
    vTaskDelay(next_frame - now);
  }
  panel->fillScreen(0);
  if (pins.backlight >= 0) digitalWrite(pins.backlight, LOW);
  SPI.end();
  stopped.store(true);
  vTaskDelete(nullptr);
}

static void fail(const char* reason) {
  Serial.printf("slate.display: ERROR %s; the TFT stays off, voice and serial keep working\n",
                reason);
  stopped.store(true);
}

bool oled_stop() {
  if (!panel) return true;
  stop_requested.store(true);
  return stopped.load();
}

void oled_test_pattern() {
  if (!panel || stopped.load()) {
    Serial.println("slate.display: ERROR the TFT is not running; see the boot log");
    return;
  }
  pattern_toggled.store(true);
}

void oled_step_clock() {
  if (!panel || stopped.load()) {
    Serial.println("slate.display: ERROR the TFT is not running; see the boot log");
    return;
  }
  clock_stepped.store(true);
}

void oled_command(const char* text) {
  char word[9] = {};
  char extra[2] = {};
  int values[6];
  int parsed = sscanf(text, " %8s %d %d %d %d %d %d %1s", word, &values[0], &values[1],
                      &values[2], &values[3], &values[4], &values[5], extra);
  if (parsed <= 0) {
    print_pins(saved ? "slate.display: TFT pins saved over serial:" : "slate.display: TFT pins from board.h:",
               pins);
    return;
  }
  Preferences store;
  if (parsed == 1 && !strcmp(word, "default")) {
    if (store.begin(STORE, false)) {
      store.remove("pins");
      store.end();
    }
    Serial.println("slate.display: cleared saved TFT pins; restarting with board.h pins");
  } else if (parsed == 7 && !strcmp(word, "pins")) {
    bool in_range = true;
    for (int value : values) in_range &= value >= -1 && value <= 48;
    Pins chosen{int8_t(values[0]), int8_t(values[1]), int8_t(values[2]),
                int8_t(values[3]), int8_t(values[4]), int8_t(values[5])};
    if (!in_range || !valid(chosen)) {
      Serial.println("slate.display: ERROR pins must be distinct free GPIOs, such as 7, 10-14, "
                     "21, 38, 39, 42, 47 or 48; backlight may be -1 for not wired");
      return;
    }
    SavedPins stored{built_in, chosen};
    if (!store.begin(STORE, false) || store.putBytes("pins", &stored, sizeof(stored)) != sizeof(stored)) {
      store.end();
      Serial.println("slate.display: ERROR could not save TFT pins");
      return;
    }
    store.end();
    print_pins("slate.display: saved TFT pins", chosen);
    Serial.println("slate.display: restarting to use them");
  } else {
    Serial.println("slate.display: use !tft | !tft pins SCK MOSI CS DC RESET BACKLIGHT | "
                   "!tft default");
    return;
  }
  Serial.flush();
  delay(100);
  ESP.restart();
}

void oled_start() {
  stop_requested.store(false);
  stopped.store(false);
  load_pins();
  print_pins(saved ? "slate.boot: TFT on saved pins" : "slate.boot: TFT on board.h pins", pins);
  if (!pixels) {
    pixels = static_cast<uint16_t*>(
        heap_caps_malloc(DISPLAY_PIXELS * sizeof(uint16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  }
  if (!pixels) {
    char reason[96];
    snprintf(reason, sizeof(reason), "no PSRAM for the %u byte frame buffer (%u bytes free)",
             unsigned(DISPLAY_PIXELS * sizeof(uint16_t)),
             unsigned(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)));
    fail(reason);
    return;
  }
  if (pins.backlight >= 0) {
    pinMode(pins.backlight, OUTPUT);
    digitalWrite(pins.backlight, HIGH);
  }
  if (!SPI.begin(pins.clk, -1, pins.data, pins.cs)) {
    fail("could not start SPI on the TFT pins");
    return;
  }
  static Panel display(&SPI, pins.cs, pins.dc, pins.reset);
  display.init(240, 320);
  display.setRotation(ROTATION);
  display.fillScreen(ST77XX_BLACK);
  panel = &display;
  BaseType_t created = xTaskCreatePinnedToCore(draw, "OLED", 6144, nullptr, 1, nullptr, 1);
  if (created != pdPASS) {
    SPI.end();
    fail("could not create the display task");
    return;
  }
  Serial.printf("slate.display: ST7789 %ux%u ready at %.2f MHz, rotation %u. The panel cannot "
                "answer back, so a black or white screen now means wiring. Press b for color "
                "bars.\n",
                DISPLAY_WIDTH, DISPLAY_HEIGHT, TFT_SPI_HZ / 1e6f, ROTATION);
}
