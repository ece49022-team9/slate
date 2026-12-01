#include "console.h"
#include "speaker.h"
#include "board.h"
#include "Arduino.h"
#include "perf.h"
#include "display.h"
#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/stream_buffer.h"
#include <algorithm>
#include <atomic>
#include <math.h>

static constexpr float SPEAKER_LEVEL_SCALE = 16.0f;
static i2s_chan_handle_t speaker_tx;
static StreamBufferHandle_t reply_audio;
static std::atomic<bool> reply_flush{false};
static std::atomic<bool> reply_writing{false};
static std::atomic<uint32_t> reply_arrived_at{0};
static std::atomic<bool> stopping{false};
static std::atomic<uint32_t> queued_bytes{0};
static std::atomic<uint32_t> played_bytes{0};
static std::atomic<uint32_t> lost_bytes{0};
static std::atomic<uint32_t> flush_mark{0};
static std::atomic<uint8_t> volume_percent{100};

void speaker_set_volume(uint8_t percent) { volume_percent.store(percent > 100 ? 100 : percent); }

uint8_t speaker_volume() { return volume_percent.load(); }

static void amplifier(bool enabled) {
#if defined(SLATE_BOARD_S3) && !defined(SLATE_PCM5102)
  if (enabled && !SPEAKER_SD_DRIVE) pinMode(SPEAKER_SD, INPUT);
  else { gpio_set_level(static_cast<gpio_num_t>(SPEAKER_SD), enabled); pinMode(SPEAKER_SD, OUTPUT); }
#endif
}
bool speaker_ready() { return speaker_tx != nullptr && !stopping.load(); }
#ifdef SLATE_BOARD_S3
static constexpr size_t REPLY_BUFFER_BYTES = SPEAKER_RATE * sizeof(int16_t) * 2;
#else
static constexpr size_t REPLY_BUFFER_BYTES = 8192;
#endif
static constexpr size_t REPLY_BLOCK_SAMPLES = 128;
static constexpr uint32_t REPLY_PREBUFFER_MS = 160;
static constexpr size_t REPLY_PREBUFFER_BYTES =
    SPEAKER_RATE * sizeof(int16_t) * REPLY_PREBUFFER_MS / 1000;
static constexpr uint32_t REPLY_SETTLE_MS = 100;
static constexpr uint32_t REPLY_WAIT_MS = 100;

unsigned speaker_buffer_ms() {
  return REPLY_BUFFER_BYTES * 1000 / (SPEAKER_RATE * sizeof(int16_t));
}

bool speaker_playing() {
  return reply_writing.load() || (reply_audio && !xStreamBufferIsEmpty(reply_audio));
}

static void play_replies(void*) {
  int16_t mono[REPLY_BLOCK_SAMPLES];
  int16_t stereo[REPLY_BLOCK_SAMPLES * 2];
  bool playing = false;
  for (;;) {
    if (reply_flush.exchange(false)) {
      uint32_t mark = flush_mark.load();
      while (int32_t(mark - played_bytes.load()) > 0) {
        size_t want = std::min<size_t>(sizeof(mono), mark - played_bytes.load());
        size_t discarded = xStreamBufferReceive(reply_audio, mono, want, 0);
        if (!discarded) break;
        played_bytes.fetch_add(discarded);
      }
      playing = false;
    }
    size_t buffered = xStreamBufferBytesAvailable(reply_audio);
    bool settled = buffered && millis() - reply_arrived_at.load() >= REPLY_SETTLE_MS;
    playing = playing || buffered >= REPLY_PREBUFFER_BYTES || settled;
    size_t bytes = playing ? xStreamBufferReceive(reply_audio, mono, sizeof(mono), 0) : 0;
    if (!bytes) {
      playing = false;
      display_submit_speaker(0.0f);
      perf_stack(PerfTask::SPEAKER);
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }
    size_t count = bytes / sizeof(int16_t);
    uint64_t energy = 0;
    int32_t gain = volume_percent.load();
    for (size_t i = 0; i < count; ++i) {
      int16_t sample = int16_t(int32_t(mono[i]) * gain / 100);
      stereo[2 * i] = stereo[2 * i + 1] = sample;
      energy += uint64_t(int32_t(sample) * int32_t(sample));
    }
    if (count) display_submit_speaker(sqrtf(float(energy) / float(count)) / SPEAKER_LEVEL_SCALE);
    reply_writing.store(true);
    size_t written = count && !stopping.load()
                         ? speaker_write(reinterpret_cast<const uint8_t*>(stereo), count * 4)
                         : 0;
    if (written < count * 4) lost_bytes.fetch_add(bytes - written / 2);
    played_bytes.fetch_add(bytes);
    reply_writing.store(false);
    perf_stack(PerfTask::SPEAKER);
  }
}

void speaker_start() {

  if (speaker_tx != nullptr) {
    return;
  }

  amplifier(false);
  stopping.store(false);
  i2s_chan_config_t channel_config =
      I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
  // Match the tone producer's blocks so DMA never transmits a partially
  // filled 511-frame default buffer when playback starts after boot.
  channel_config.dma_frame_num = 128;
  channel_config.auto_clear = true;

  esp_err_t error = i2s_new_channel(&channel_config, &speaker_tx, nullptr);
  if (error != ESP_OK) {
    console_printf("slate.speaker: allocate I2S1 failed: %s\n", esp_err_to_name(error));
    return;
  }

  i2s_std_config_t config = {
      .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SPEAKER_RATE),
      .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT,
        I2S_SLOT_MODE_STEREO),
      .gpio_cfg = {
          .mclk = I2S_GPIO_UNUSED,
          .bclk = static_cast<gpio_num_t>(SPEAKER_BCLK),
          .ws = static_cast<gpio_num_t>(SPEAKER_LRCLK),
          .dout = static_cast<gpio_num_t>(SPEAKER_DIN),
          .din = I2S_GPIO_UNUSED,
          .invert_flags = {
              .mclk_inv = false,
              .bclk_inv = false,
              .ws_inv = false,
          },
      },
  };

#ifdef SLATE_PCM5102
  // At 16 kHz the PCM5102's BCK PLL requires 64 clocks per stereo frame.
  // Expand PCM explicitly to full-width words before DMA.
  config.slot_cfg.data_bit_width = I2S_DATA_BIT_WIDTH_32BIT;
  config.slot_cfg.slot_bit_width = I2S_SLOT_BIT_WIDTH_32BIT;
  config.slot_cfg.ws_width = 32;
#endif
  error = i2s_channel_init_std_mode(speaker_tx, &config);
  if (error == ESP_OK) error = i2s_channel_enable(speaker_tx);
  if (error != ESP_OK) {
    console_printf("slate.speaker: initialize failed: %s\n", esp_err_to_name(error));
    i2s_del_channel(speaker_tx);
    speaker_tx = nullptr;
    return;
  }

  if (!reply_audio) {
#ifdef SLATE_BOARD_S3
    reply_audio = xStreamBufferCreateWithCaps(REPLY_BUFFER_BYTES, 1, MALLOC_CAP_SPIRAM);
#else
    reply_audio = xStreamBufferCreate(REPLY_BUFFER_BYTES, 1);
#endif
    configASSERT(reply_audio);
    configASSERT(xTaskCreate(play_replies, "Speaker", 4096, nullptr, 3, nullptr) == pdPASS);
  }

  amplifier(true);
#ifdef SLATE_PCM5102
  console_line("slate.speaker: PCM5102 explicit 32-bit PCM, LRCLK=16000 BCLK=1024000; GPIO16 untouched");
#elif defined(SLATE_BOARD_S3)
  console_printf("slate.speaker: MAX98357A on BCLK=%d LRCLK=%d DIN=%d, 16-bit Philips I2S at LRCLK=%d "
                "BCLK=%d; SD_MODE GPIO%d %s\n",
                SPEAKER_BCLK, SPEAKER_LRCLK, SPEAKER_DIN, SPEAKER_RATE, SPEAKER_RATE * 32, SPEAKER_SD,
                SPEAKER_SD_DRIVE ? "driven high, amp on" : "released to the board's bias");
#endif

}

size_t speaker_write(const uint8_t* data, size_t bytes) {
  if (speaker_tx == nullptr || data == nullptr || bytes % 4 != 0) {
    return 0;
  }
  size_t written = 0;

#ifdef SLATE_PCM5102
  int32_t expanded[128];
  size_t consumed = 0;
  while (consumed < bytes) {
    size_t count = min(size_t(128), (bytes - consumed) / sizeof(int16_t));
    for (size_t i = 0; i < count; ++i) {
      int16_t sample;
      memcpy(&sample, data + consumed + i * sizeof(sample), sizeof(sample));
      expanded[i] = int32_t(sample) * 65536;
    }
    esp_err_t error = i2s_channel_write(speaker_tx, expanded, count * sizeof(int32_t), &written, 1000);
    if (error != ESP_OK || written != count * sizeof(int32_t)) {
      console_printf("slate.speaker: PCM5102 write failed: %s bytes=%u\n", esp_err_to_name(error), unsigned(written));
      return consumed;
    }
    consumed += count * sizeof(int16_t);
  }
  return consumed;
#else
  esp_err_t error = i2s_channel_write(
      speaker_tx,
      data,
      bytes,
      &written,
      1000);

  if (error != ESP_OK) {
    console_printf("slate.speaker: write failed: %s\n", esp_err_to_name(error));
    return 0;
  }

  return written;
#endif
}

void speaker_play(const uint8_t* pcm, size_t bytes) {
  if (!reply_audio || stopping.load() || bytes % sizeof(int16_t)) {
    lost_bytes.fetch_add(bytes);
    return;
  }
  reply_arrived_at.store(millis());
  size_t sent = xStreamBufferSend(reply_audio, pcm, bytes, pdMS_TO_TICKS(REPLY_WAIT_MS));
  queued_bytes.fetch_add(sent);
  if (sent < bytes) {
    lost_bytes.fetch_add(bytes - sent);
    static uint32_t last_overflow;
    if (millis() - last_overflow >= 1000) {
      console_printf("slate.speaker: reply buffer stayed full for %u ms, dropped %u bytes\n",
                    unsigned(REPLY_WAIT_MS), unsigned(bytes - sent));
      last_overflow = millis();
    }
  }
}

void speaker_flush() {
  flush_mark.store(queued_bytes.load());
  reply_flush.store(true);
}

uint32_t speaker_queued() { return queued_bytes.load(); }

uint32_t speaker_played() { return played_bytes.load(); }

uint32_t speaker_lost() { return lost_bytes.load(); }

bool speaker_stop() {
  amplifier(false);
  if (!speaker_tx) return true;
  stopping.store(true);
  speaker_flush();
  for (int waited = 0; reply_writing.load() && waited < 100; ++waited) delay(1);
  if (reply_writing.load()) return false;
  if (i2s_channel_disable(speaker_tx) != ESP_OK) return false;
  if (i2s_del_channel(speaker_tx) != ESP_OK) return false;
  speaker_tx = nullptr;
  return true;
}
void speaker_test() {
  const int frequency = 440;
  const int duration_ms = 500;

  const int samples = SPEAKER_RATE * duration_ms / 1000;

  int16_t buffer[256];

  for (int i = 0; i < samples; i += 128) {
    int count = min(128, samples - i);

    for (int j = 0; j < count; j++) {
      float t = (float)(i + j) / SPEAKER_RATE;
      int16_t sample =
          (int16_t)(sin(2.0 * PI * frequency * t) * 2000);

      buffer[j * 2] = sample;
      buffer[j * 2 + 1] = sample;
    }

    size_t bytes = count * 2 * sizeof(int16_t);
    if (speaker_write((const uint8_t*)buffer, bytes) != bytes) {
      console_line("slate.speaker: test tone incomplete");
      return;
    }
  }
}
