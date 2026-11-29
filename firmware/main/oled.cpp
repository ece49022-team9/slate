#include <Arduino.h>
#include <atomic>
#include <Adafruit_SSD1351.h>
#include <SPI.h>
#include "board.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "display.h"
#include "oled.h"
#include "perf.h"

static Adafruit_SSD1351* oled;
static uint16_t pixels[DISPLAY_PIXELS];
static std::atomic<bool> stop_requested{false};
static std::atomic<bool> stopped{false};

static void draw(void*) {
  constexpr TickType_t frame_ticks = pdMS_TO_TICKS(30) > 0 ? pdMS_TO_TICKS(30) : 1;
  constexpr TickType_t period_ticks =
      pdMS_TO_TICKS(1000 / OLED_FRAME_HZ) > 0 ? pdMS_TO_TICKS(1000 / OLED_FRAME_HZ) : 1;
  static_assert(DISPLAY_PIXELS * 16ull * OLED_FRAME_HZ * 100 <= OLED_SPI_HZ * 85ull,
                "OLED_FRAME_HZ needs more than 85% of the SPI bandwidth at OLED_SPI_HZ");
  TickType_t next_frame = xTaskGetTickCount();
  uint32_t report_started = millis();
  uint32_t frames = 0;
  DisplayRect changed[2];
  while (!stop_requested.load()) {
    uint32_t frame = xTaskGetTickCount() / frame_ticks;
    int64_t started = esp_timer_get_time();
    display_render(display_get_state(), frame, pixels, true, changed);
    int64_t rendered = esp_timer_get_time();
    oled->drawRGBBitmap(0, 0, pixels, DISPLAY_WIDTH, DISPLAY_HEIGHT);
    perf_time(PerfTimer::RENDER, uint32_t(rendered - started));
    perf_time(PerfTimer::SPI, uint32_t(esp_timer_get_time() - rendered));
    perf_stack(PerfTask::OLED);
    ++frames;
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
  oled->fillScreen(0);
  SPI.end();
  stopped.store(true);
  vTaskDelete(nullptr);
}

void oled_test_pattern() {
  Serial.println("slate.display: color bars need the TFT image, slate-s3-voice-test-tft");
}

void oled_step_clock() {
  Serial.println("slate.display: the SPI clock step needs the TFT image, slate-s3-voice-test-tft");
}

void oled_command(const char*) {
  Serial.println("slate.display: !tft needs the TFT image, slate-s3-voice-test-tft");
}

bool oled_stop() {
  if (!oled) return true;
  stop_requested.store(true);
  return stopped.load();
}

void oled_start() {
  stop_requested.store(false);
  stopped.store(false);
  SPI.begin(OLED_CLK, -1, OLED_DATA, OLED_CS);
  static Adafruit_SSD1351 panel(DISPLAY_WIDTH, DISPLAY_HEIGHT, &SPI,
                                OLED_CS, OLED_DC, OLED_RESET);
  oled = &panel;
  oled->begin(OLED_SPI_HZ);
  oled->setRotation(0);
  oled->fillScreen(0);
#ifdef SLATE_BRINGUP
  oled->fillRect(0, 0, 42, 32, 0xf800);
  oled->fillRect(42, 0, 43, 32, 0x07e0);
  oled->fillRect(85, 0, 43, 32, 0x001f);
  oled->setCursor(4, 48);
  oled->setTextColor(0xffff);
  oled->print("SLATE SSD1351");
  delay(1000);
#endif
  BaseType_t created = xTaskCreatePinnedToCore(draw, "OLED", 4096, nullptr, 1, nullptr, 1);
  if (created != pdPASS) {
    ESP_LOGE("slate.oled", "Could not create display task");
    oled->fillScreen(0);
    SPI.end();
    return;
  }
  ESP_LOGI("slate.oled", "SSD1351 ready: 128x128 RGB565");
}
