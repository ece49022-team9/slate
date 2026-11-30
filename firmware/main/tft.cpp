#include <Arduino.h>
#include <atomic>
#include <Adafruit_ST7789.h>
#include <SPI.h>
#include "console.h"
#include "board.h"
#include "esp_heap_caps.h"
#include "esp_rom_crc.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "display.h"
#include "display_tft.h"
#include "oled.h"
#include "perf.h"

namespace {
constexpr uint32_t SETUP_HZ = 8000000;
constexpr uint32_t CLOCKS[] = {TFT_SPI_HZ, 16000000, 8000000, 40000000};

class Panel : public Adafruit_ST7789 {
 public:
  using Adafruit_ST7789::Adafruit_ST7789;
  void begin(uint32_t) override { Adafruit_ST77xx::begin(SETUP_HZ); }
};
}

static Panel* panel;
static uint16_t* pixels;
static uint16_t line[DISPLAY_WIDTH];
static std::atomic<bool> stop_requested{false};
static std::atomic<bool> stopped{false};
static std::atomic<bool> pattern_toggled{false};
static std::atomic<bool> clock_stepped{false};
static std::atomic<bool> flip_requested{false};
static uint8_t rotation = TFT_ROTATION;
static_assert(TFT_ROTATION == 0 || TFT_ROTATION == 2, "the enclosure is portrait: rotation 0 or 2");

static void setup_panel(uint32_t clock) {
  panel->init(240, 320);
  panel->setRotation(rotation);
  panel->setSPISpeed(clock);
  panel->fillScreen(ST77XX_BLACK);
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
    uint8_t size = int16_t(strlen(names[i]) * 12 - 2) <= bar ? 2 : 1;
    int16_t text_width = int16_t(strlen(names[i]) * 6 * size - size);
    panel->setTextSize(size);
    panel->setTextColor(inks[i], colors[i]);
    panel->setCursor(left + (bar - text_width) / 2, size == 2 ? 75 : 78);
    panel->print(names[i]);
  }
  panel->drawRect(0, 0, width, height, ST77XX_WHITE);
  label(4, 4, "TL", ST77XX_WHITE, ST77XX_BLACK);
  label(width - 26, 4, "TR", ST77XX_WHITE, ST77XX_BLACK);
  label(4, height - 18, "BL", ST77XX_WHITE, ST77XX_BLACK);
  label(width - 26, height - 18, "BR", ST77XX_WHITE, ST77XX_BLACK);
  char text[32];
  snprintf(text, sizeof(text), "ST7789 %dx%d", width, height);
  label((width - int16_t(strlen(text) * 12 - 2)) / 2, 148, text, ST77XX_YELLOW, ST77XX_BLACK);
  snprintf(text, sizeof(text), "SPI %.2f MHZ ROT %u", clock / 1e6f, unsigned(rotation));
  label((width - int16_t(strlen(text) * 12 - 2)) / 2, 172, text, ST77XX_CYAN, ST77XX_BLACK);
  constexpr char hint[] = "b: back to the orb   k: next SPI clock";
  panel->setTextSize(1);
  panel->setTextColor(ST77XX_WHITE, ST77XX_BLACK);
  panel->setCursor((width - int16_t(strlen(hint) * 6 - 1)) / 2, 204);
  panel->print(hint);
}

static void report_clock(uint32_t clock) {
  console_printf("slate.display: SPI clock %.2f MHz\n", clock / 1e6f);
}

namespace {
constexpr uint8_t SCREEN_MAGIC[] = {0x01, 'S', 'C', 'R', 'N'};
constexpr uint8_t SCREEN_VERSION = 1;
constexpr uint8_t SCREEN_RAW = 1;
constexpr uint8_t SCREEN_RUNS = 2;
constexpr uint8_t SCREEN_PATTERN = 1;
constexpr size_t SCREEN_HEADER = 24;
constexpr size_t SCREEN_BYTES = DISPLAY_PIXELS * sizeof(uint16_t);
constexpr uint32_t SCREEN_WAIT_MS = 1000;
constexpr uint32_t SCREEN_STALL_MS = 2000;
enum : uint8_t { SCREEN_IDLE, SCREEN_WANTED, SCREEN_COPYING, SCREEN_TAKEN };
}

static uint16_t* screen_copy;
static uint8_t* screen_message;
static TaskHandle_t screen_sender;
static std::atomic<bool> screen_busy{false};
static std::atomic<uint8_t> screen_stage{SCREEN_IDLE};
static uint32_t screen_frames;
static uint32_t screen_frame;
static uint8_t screen_flags;
static uint32_t screen_copy_us;

static void put16(uint8_t* at, uint16_t value) {
  at[0] = uint8_t(value);
  at[1] = uint8_t(value >> 8);
}

static void put32(uint8_t* at, uint32_t value) {
  for (unsigned i = 0; i < 4; ++i) at[i] = uint8_t(value >> (8 * i));
}

static size_t encode_runs(const uint16_t* source, size_t count, uint8_t* out, size_t capacity) {
  size_t used = 0;
  size_t i = 0;
  while (i < count) {
    size_t run = 1;
    while (i + run < count && run < 0x7FFF && source[i + run] == source[i]) ++run;
    if (run >= 3) {
      if (used + 4 > capacity) return 0;
      put16(out + used, uint16_t(0x8000 | run));
      put16(out + used + 2, source[i]);
      used += 4;
      i += run;
      continue;
    }
    size_t start = i;
    size_t literal = 0;
    while (i < count && literal < 0x7FFF) {
      if (literal && i + 2 < count && source[i] == source[i + 1] && source[i] == source[i + 2]) break;
      ++i;
      ++literal;
    }
    if (used + 2 + literal * 2 > capacity) return 0;
    put16(out + used, uint16_t(literal));
    for (size_t k = 0; k < literal; ++k) put16(out + used + 2 + 2 * k, source[start + k]);
    used += 2 + literal * 2;
  }
  return used;
}

static void offer_screen(bool pattern) {
  if (!pattern) ++screen_frames;
  uint8_t wanted = SCREEN_WANTED;
  if (!screen_stage.compare_exchange_strong(wanted, SCREEN_COPYING)) return;
  int64_t started = esp_timer_get_time();
  memcpy(screen_copy, pixels, SCREEN_BYTES);
  screen_copy_us = uint32_t(esp_timer_get_time() - started);
  screen_frame = screen_frames;
  screen_flags = pattern ? SCREEN_PATTERN : 0;
  screen_stage.store(SCREEN_TAKEN);
  xTaskNotifyGive(screen_sender);
}

static void send_screen(void*) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    screen_stage.store(SCREEN_WANTED);
    if (!ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(SCREEN_WAIT_MS))) {
      uint8_t wanted = SCREEN_WANTED;
      if (screen_stage.compare_exchange_strong(wanted, SCREEN_IDLE)) {
        console_printf("slate.screen: ERROR the display task did not hand over a frame within %lu ms\n",
                       static_cast<unsigned long>(SCREEN_WAIT_MS));
        screen_busy.store(false);
        continue;
      }
      ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    }
    int64_t started = esp_timer_get_time();
    uint8_t* payload = screen_message + SCREEN_HEADER;
    uint8_t format = SCREEN_RUNS;
    size_t size = encode_runs(screen_copy, DISPLAY_PIXELS, payload, SCREEN_BYTES);
    if (!size) {
      format = SCREEN_RAW;
      size = SCREEN_BYTES;
      for (size_t i = 0; i < DISPLAY_PIXELS; ++i) put16(payload + 2 * i, screen_copy[i]);
    }
    memcpy(screen_message, SCREEN_MAGIC, sizeof(SCREEN_MAGIC));
    screen_message[5] = SCREEN_VERSION;
    screen_message[6] = format;
    screen_message[7] = screen_flags;
    put16(screen_message + 8, DISPLAY_WIDTH);
    put16(screen_message + 10, DISPLAY_HEIGHT);
    put32(screen_message + 12, screen_frame);
    put32(screen_message + 16, screen_copy_us);
    put32(screen_message + 20, uint32_t(size));
    put32(payload + size, esp_rom_crc32_le(0, screen_message + sizeof(SCREEN_MAGIC),
                                           SCREEN_HEADER - sizeof(SCREEN_MAGIC) + size));
    int64_t encoded = esp_timer_get_time();
    size_t total = SCREEN_HEADER + size + 4;
    size_t sent = console_write_whole(screen_message, total, SCREEN_STALL_MS);
    int64_t finished = esp_timer_get_time();
    uint32_t frame = screen_frame;
    uint32_t copy_us = screen_copy_us;
    screen_stage.store(SCREEN_IDLE);
    screen_busy.store(false);
    if (sent == total) {
      console_printf("slate.screen: frame %lu sent %u bytes (%s) in %lu us; copy %lu us, encode %lu us\n",
                     static_cast<unsigned long>(frame), unsigned(total),
                     format == SCREEN_RUNS ? "runs" : "raw",
                     static_cast<unsigned long>(finished - encoded),
                     static_cast<unsigned long>(copy_us),
                     static_cast<unsigned long>(encoded - started));
    } else {
      console_printf("slate.screen: ERROR the host stopped reading for %lu ms; sent %u of %u bytes\n",
                     static_cast<unsigned long>(SCREEN_STALL_MS), unsigned(sent), unsigned(total));
    }
  }
}

static void draw(void*) {
  constexpr TickType_t frame_ticks = pdMS_TO_TICKS(30) > 0 ? pdMS_TO_TICKS(30) : 1;
  constexpr TickType_t period_ticks =
      pdMS_TO_TICKS(1000 / TFT_FRAME_HZ) > 0 ? pdMS_TO_TICKS(1000 / TFT_FRAME_HZ) : 1;
  static_assert(DISPLAY_ORB_PIXELS * 16ull * TFT_FRAME_HZ * 100 <= TFT_SPI_HZ * 85ull,
                "TFT_FRAME_HZ needs more than 85% of the SPI bandwidth for the orb at TFT_SPI_HZ; at 16 MHz use frame_hz 23");
  TickType_t next_frame = xTaskGetTickCount();
  uint32_t report_started = millis();
  uint32_t frames = 0;
  unsigned clock_index = 0;
  bool full = true;
  bool pattern = false;
  DisplayRect changed[DISPLAY_RECTS];
  while (!stop_requested.load()) {
    if (pattern_toggled.exchange(false)) {
      pattern = !pattern;
      if (pattern) draw_pattern(CLOCKS[clock_index]);
      full = !pattern;
      console_line(pattern ? "slate.display: color bars on; press b to go back to the orb"
                             : "slate.display: color bars off");
    }
    if (flip_requested.exchange(false)) {
      rotation ^= 2;
      setup_panel(CLOCKS[clock_index]);
      console_printf("slate.display: rotation %u until reboot; set tft.rotation in board.toml to keep it\n",
                    unsigned(rotation));
      if (pattern) draw_pattern(CLOCKS[clock_index]);
      else full = true;
    }
    if (clock_stepped.exchange(false)) {
      clock_index = (clock_index + 1) % (sizeof(CLOCKS) / sizeof(CLOCKS[0]));
      setup_panel(CLOCKS[clock_index]);
      report_clock(CLOCKS[clock_index]);
      if (pattern) draw_pattern(CLOCKS[clock_index]);
      else full = true;
    }
    if (!pattern) {
      uint32_t frame = xTaskGetTickCount() / frame_ticks;
      int64_t started = esp_timer_get_time();
      unsigned count = display_render(display_get_state(), frame, pixels, full, changed);
      full = false;
      static unsigned overflows_seen = 0;
      if (display_tft_overflows() != overflows_seen) {
        overflows_seen = display_tft_overflows();
        console_printf("slate.display: ERROR the screen needs more than the display list holds "
                      "(%u times); some items were left out\n", overflows_seen);
      }
      int64_t rendered = esp_timer_get_time();
      for (unsigned i = 0; i < count; ++i) push(changed[i]);
      perf_time(PerfTimer::RENDER, uint32_t(rendered - started));
      perf_time(PerfTimer::SPI, uint32_t(esp_timer_get_time() - rendered));
      ++frames;
    }
    offer_screen(pattern);
    perf_stack(PerfTask::OLED);
    uint32_t elapsed = millis() - report_started;
    if (elapsed >= 2000) {
      console_printf("slate.oled: %lu frames in %lu ms (%.1f fps)\n",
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
  if (TFT_BACKLIGHT >= 0) digitalWrite(TFT_BACKLIGHT, LOW);
  SPI.end();
  stopped.store(true);
  vTaskDelete(nullptr);
}

static void fail(const char* reason) {
  console_printf("slate.display: ERROR %s; the TFT stays off, voice and serial keep working\n",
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
    console_line("slate.display: ERROR the TFT is not running; see the boot log");
    return;
  }
  pattern_toggled.store(true);
}

void oled_flip() {
  if (!panel || stopped.load()) {
    console_line("slate.display: ERROR the TFT is not running; see the boot log");
    return;
  }
  flip_requested.store(true);
}

void oled_step_clock() {
  if (!panel || stopped.load()) {
    console_line("slate.display: ERROR the TFT is not running; see the boot log");
    return;
  }
  clock_stepped.store(true);
}

void oled_start() {
  stop_requested.store(false);
  stopped.store(false);
  console_printf("slate.boot: TFT on SCK=%d MOSI=%d CS=%d DC=%d RESET=%d BACKLIGHT=%d\n", TFT_CLK,
                TFT_DATA, TFT_CS, TFT_DC, TFT_RESET, TFT_BACKLIGHT);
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
  if (TFT_BACKLIGHT >= 0) {
    pinMode(TFT_BACKLIGHT, OUTPUT);
    digitalWrite(TFT_BACKLIGHT, HIGH);
  }
  if (!SPI.begin(TFT_CLK, -1, TFT_DATA, TFT_CS)) {
    fail("could not start SPI on the TFT pins");
    return;
  }
  static Panel display(&SPI, TFT_CS, TFT_DC, TFT_RESET);
  panel = &display;
  setup_panel(TFT_SPI_HZ);
  BaseType_t created = xTaskCreatePinnedToCore(draw, "OLED", 6144, nullptr, 1, nullptr, 1);
  if (created != pdPASS) {
    SPI.end();
    fail("could not create the display task");
    return;
  }
  console_printf("slate.display: ST7789 %ux%u set up at %.0f MHz, drawing at %.2f MHz, rotation "
                "%u. The panel cannot answer back. Press b for color bars; if the screen stays "
                "black or white, press k to set it up again and draw at the next clock.\n",
                DISPLAY_WIDTH, DISPLAY_HEIGHT, SETUP_HZ / 1e6f, TFT_SPI_HZ / 1e6f, unsigned(rotation));
}

void oled_send_screen() {
  if (!panel || stopped.load()) {
    console_line("slate.screen: ERROR the TFT is not running; see the boot log");
    return;
  }
  if (screen_busy.exchange(true)) {
    console_line("slate.screen: busy sending the last frame");
    return;
  }
  if (!screen_copy) {
    screen_copy = static_cast<uint16_t*>(
        heap_caps_malloc(SCREEN_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  }
  if (!screen_message) {
    screen_message = static_cast<uint8_t*>(
        heap_caps_malloc(SCREEN_HEADER + SCREEN_BYTES + 4, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  }
  if (!screen_copy || !screen_message) {
    console_printf("slate.screen: ERROR no PSRAM for the %u byte screen copy (%u bytes free)\n",
                   unsigned(2 * SCREEN_BYTES + SCREEN_HEADER + 4),
                   unsigned(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)));
    screen_busy.store(false);
    return;
  }
  if (!screen_sender && xTaskCreate(send_screen, "screen", 4096, nullptr, 1, &screen_sender) != pdPASS) {
    screen_sender = nullptr;
    console_line("slate.screen: ERROR could not create the screen sender task");
    screen_busy.store(false);
    return;
  }
  xTaskNotifyGive(screen_sender);
}
