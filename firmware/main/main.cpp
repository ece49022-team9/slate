#ifndef SLATE_BRINGUP
#include <Arduino.h>
#include <atomic>
#include <math.h>
#include <string.h>
#include "console.h"
#include "board.h"
#include "slate_state.h"
#include "mic.h"
#include "pdm.h"
#include "oled.h"
#include "speaker.h"
#include "power.h"
#include "perf.h"
#include "cloud.h"
#include "device_command.h"
#include "display.h"
<<<<<<< HEAD
#ifdef SLATE_TFT
#include <WiFi.h>
#endif
#ifdef SLATE_DISPLAY_FIXTURES
#include <ArduinoJson.h>
#include "display_fixture.h"
=======
#ifdef SLATE_WAKE
#include "wake.h"
>>>>>>> 2663a99 (Integrate on-device hey slate wake word detection on TFT and PCB S3 images with mic gate and mute coexistence)
#endif

static std::atomic<bool> speaker_test_running{false};

static void finish_shutdown() {
  static bool requested = false;
  static bool finished = false;
  static uint32_t requested_at = 0;
  if (finished) return;
  if (!requested) {
    requested = true;
    requested_at = millis();
  }
  if (uint32_t(millis() - requested_at) >= 3000) {
    console_line("power: shutdown cleanup timed out; power retained");
    finished = true;
    return;
  }
#ifndef SLATE_SPEAKER_TEST
  bool capture_stopped = pdm_stop();
  bool display_stopped = oled_stop();
  if (!capture_stopped || !display_stopped) return;
#endif
  if (speaker_test_running.load()) return;
#ifndef SLATE_SPEAKER_TEST
  mic_set_state(IDLE);
#endif
  if (!speaker_stop()) {
    console_line("power: speaker cleanup failed; power retained");
    finished = true;
    return;
  }
  power_finish_shutdown();
  finished = true;
}

#ifdef SLATE_SPEAKER_TEST
void setup() {
  power_start();
  Serial.begin(921600);
  speaker_start();
  console_line("slate.speaker: ready");
  speaker_test();
}

void loop() {
  if (power_update()) finish_shutdown();
  delay(POWER_ENABLED ? 20 : 500);
}
#else

static void play_speaker_test(void*) {
  speaker_test();
  speaker_test_running.store(false);
  vTaskDelete(nullptr);
}

void setup() {
  power_start();
#if ARDUINO_USB_CDC_ON_BOOT && ARDUINO_USB_MODE
  Serial.setRxBufferSize(1024);
  Serial.setTxBufferSize(4096);
  Serial.setTxTimeoutMs(0);
#endif
#ifdef SLATE_DISPLAY_FIXTURES
  Serial.setRxBufferSize(1024);
#endif
  Serial.begin(921600);
#ifdef SLATE_PCB
  pinMode(FUTURE_HAPTICS_EN, OUTPUT);
  digitalWrite(FUTURE_HAPTICS_EN, LOW);
  pinMode(LED_STATUS, OUTPUT);
  console_printf("slate.boot: PCB image, status LED on GPIO%d blinks while the main loop runs; "
                "power latch %s, haptics off\n", LED_STATUS, POWER_ENABLED ? "on" : "off");
#endif
  mic_start();
  slate_start();
  pdm_start();
  speaker_start();
  console_printf("slate.boot: %s PDM mic on CLK=%d DATA=%d\n", BOARD_MCU, MIC_CLK, MIC_DATA);
  cloud_start();
  oled_start();
#ifdef SLATE_WAKE
  wake_start();
#endif
#ifdef SLATE_BOARD_S3
  pinMode(CONSOLE_BOOT, INPUT_PULLUP);
#endif
#ifdef SLATE_TFT
  console_line("slate.boot: Send 0-5 to change state, l/r/m to pick a mic, a/x to stream audio, t to test speaker, c to toggle a live call, y or n to answer an approval, z to clear the display, b for TFT color bars, k for the next TFT SPI clock, u to turn the TFT upside down, v to send the screen as an image"
#ifdef SLATE_WAKE
               ", w to toggle the wake word, q to toggle wake word test mode, f or F to stream wake features"
#endif
  );
#else
  console_printf("slate.boot: OLED on CLK=%d MOSI=%d CS=%d DC=%d RESET=%d at %u Hz\n",
                OLED_CLK, OLED_DATA, OLED_CS, OLED_DC, OLED_RESET, OLED_SPI_HZ);
  console_line("slate.boot: Send 0-5 to change state, l/r/m to pick a mic, a/x to stream audio, t to test speaker, c to toggle a live call, y or n to answer an approval, z to clear the display");
#endif
  console_line("slate.state: 0");
}

#ifdef SLATE_BOARD_S3
static void read_boot_button() {
  static bool armed = false, pressed = false, raw = false, answered = false, pending = false,
              reopened = false;
  static uint32_t changed_at = 0, pressed_at = 0;
  uint32_t now = millis();
  bool level = digitalRead(CONSOLE_BOOT) == LOW;
  if (level != raw) {
    raw = level;
    changed_at = now;
  }
  if (now - changed_at < 30) return;
  if (!armed) {
    armed = !raw;
    pressed = raw;
    return;
  }
  if (raw != pressed) {
    pressed = raw;
    if (pressed) {
      pressed_at = now;
      answered = reopened = false;
      pending = cloud_approval_pending();
    } else if (pending && !answered && cloud_approval_pending()) {
      cloud_answer_approval(false);
    }
  }
  if (pressed && pending && !answered && now - pressed_at >= 1000 &&
      cloud_approval_pending()) {
    answered = true;
    cloud_answer_approval(true);
  }
  if (pressed && !pending && !reopened && now - pressed_at >= 5000 && !cloud_approval_pending()) {
    reopened = true;
    console_line("slate.button: BOOT held 5 s; opening setup");
    cloud_provision("setup");
  }
}
#endif

#ifdef SLATE_DISPLAY_FIXTURES
static void show_fixture(const char* text) {
  JsonDocument document;
  DeserializationError error = deserializeJson(document, text);
  if (error) {
    console_printf("slate.display.fixture: ERROR %s\n", error.c_str());
    return;
  }
  display_fixture(document);
  console_printf("slate.display.fixture: %s\n", document["name"] | "unnamed");
}
#endif

#ifdef SLATE_TFT
static int8_t wifi_bars() {
  if (!WiFi.isConnected()) return 3;
  int32_t rssi = WiFi.RSSI();
  return rssi >= -60 ? 3 : rssi >= -70 ? 2 : 1;
}

static void report_device() {
  static uint32_t reported_at;
  static bool reported;
  if (reported && millis() - reported_at < 2000) return;
  reported = true;
  reported_at = millis();
  PowerStatus power = power_status();
  int8_t battery = -1;
  if (power.battery_valid && isfinite(power.battery_percent)) {
    battery = int8_t(lroundf(fminf(100.0f, fmaxf(0.0f, power.battery_percent))));
  }
  display_set_device({wifi_bars(), battery, power.charger == PowerChargerState::Charging});
}
#endif

static void send_audio(const int16_t* samples, size_t count) {
  uint8_t frame[3 + MIC_FRAME_SAMPLES * sizeof(int16_t)];
  count = count < MIC_FRAME_SAMPLES ? count : MIC_FRAME_SAMPLES;
  uint16_t bytes = count * sizeof(int16_t);
  frame[0] = 0;
  frame[1] = uint8_t(bytes);
  frame[2] = uint8_t(bytes >> 8);
  memcpy(frame + 3, samples, bytes);
  console_write(frame, 3 + bytes);
}

void loop() {
  power_set_approval(cloud_approval_pending());
  bool shutting_down = power_update();
  static SlateState reported_state = IDLE;
  static bool streaming = false;
  static uint32_t last_meter = 0;
  static uint32_t meter_samples = 0;
  if (shutting_down) {
    streaming = false;
    finish_shutdown();
    delay(20);
    return;
  }
  static uint64_t meter_energy = 0;
  static int32_t meter_peak = 0;
  static char command[768];
  static unsigned command_size = 0;
  static bool command_open = false, command_overflow = false;
  static char command_kind;
  static uint32_t command_heard = 0;
  if (command_open && millis() - command_heard >= 2000) {
    console_line(command_kind == '@' ? "slate.device.error: command timed out"
                                        : "slate.net: provisioning command timed out");
    memset(command, 0, sizeof(command));
    command_open = command_overflow = false;
    command_size = 0;
  }
  while (Serial.available()) {
    char key = Serial.read();
    command_heard = millis();
    if (command_open) {
      if (key == '\n') {
        if (!command_overflow) {
          command[command_size] = 0;
          if (command_kind == '@') device_serial_command(command);
#ifdef SLATE_DISPLAY_FIXTURES
          else if (command_kind == '%') show_fixture(command);
#endif
          else cloud_provision(command);
          memset(command, 0, sizeof(command));
        } else {
          console_line(command_kind == '@' ? "slate.device.error: command too long"
                                              : "slate.net: provisioning command too long");
        }
        command_open = command_overflow = false;
        command_size = 0;
      } else if (command_size < (command_kind == '@' ? 191 : sizeof(command) - 1)) {
        command[command_size++] = key;
      } else {
        command_overflow = true;
      }
#ifdef SLATE_DISPLAY_FIXTURES
    } else if (key == '@' || key == '!' || key == '%') {
#else
    } else if (key == '@' || key == '!') {
#endif
      command_open = true;
      command_kind = key;
    } else if (key >= '0' && key <= '5') {
      slate_request_state(static_cast<SlateState>(key - '0'));
    } else if (key == 'l' || key == 'r' || key == 'm') {
      MicChannel channel = key == 'l' ? MicChannel::LEFT
                           : key == 'r' ? MicChannel::RIGHT : MicChannel::MIX;
      console_printf("slate.mic.channel: %c %s\n", key,
                    mic_configure(channel) ? "selected" : "stop listening first");
    } else if (key == 'a' || key == 'x') {
      streaming = key == 'a';
      console_printf("slate.audio: %s\n", streaming ? "streaming" : "off");
    } else if (key == 't' && !speaker_test_running.exchange(true)) {
      if (xTaskCreate(play_speaker_test, "speaker-test", 4096, nullptr, 5,
                      nullptr) != pdPASS) {
        speaker_test_running.store(false);
        console_line("slate.speaker: could not start test");
      }
    } else if (key == 'c') {
      cloud_toggle_live();
    } else if (key == 'y' || key == 'n') {
      cloud_answer_approval(key == 'y');
#ifdef SLATE_WAKE
    } else if (key == 'w') {
      wake_toggle();
    } else if (key == 'v') {
      wake_toggle_test();
    } else if (key == 'f' || key == 'F') {
      wake_toggle_trace(key == 'F');
#endif
    } else if (key == 'z') {
      display_clear();
      console_line("slate.display: cleared");
#ifdef SLATE_TFT
    } else if (key == 'b') {
      oled_test_pattern();
    } else if (key == 'k') {
      oled_step_clock();
    } else if (key == 'u') {
      oled_flip();
    } else if (key == 'v') {
      oled_send_screen();
#endif
    }
  }
#ifdef SLATE_TFT
  report_device();
#endif
  PowerPress press = power_take_press();
  if (press != PowerPress::NONE && cloud_approval_pending()) {
    cloud_answer_approval(press == PowerPress::HOLD);
  }
#ifdef SLATE_BOARD_S3
  read_boot_button();
#endif
  SlateState state = slate_get_state();
  if (state != reported_state) {
    console_printf("slate.state: %u\n", static_cast<unsigned>(state));
    reported_state = state;
  }
  if ((cloud_live() && state != SLATE_MUTE) || state == SLATE_LISTEN ||
      (state == SLATE_TRANSCRIBE && cloud_recording())) {
    int16_t samples[MIC_FRAME_SAMPLES];
    size_t count;
    while ((count = mic_read(samples, MIC_FRAME_SAMPLES)) > 0) {
      if (streaming) send_audio(samples, count);
      cloud_audio(samples, count);
      for (size_t i = 0; i < count; ++i) {
        int32_t sample = samples[i];
        int32_t magnitude = sample < 0 ? -sample : sample;
        meter_energy += uint64_t(sample * sample);
        if (magnitude > meter_peak) meter_peak = magnitude;
      }
      meter_samples += count;
    }
    if (millis() - last_meter >= 500) {
      float rms = meter_samples ? sqrtf(float(meter_energy) / meter_samples) : 0;
      console_printf("slate.mic: %lu samples, rms=%.0f, peak=%d\n",
                    static_cast<unsigned long>(meter_samples), rms, meter_peak);
      last_meter = millis();
      meter_samples = 0;
      meter_energy = 0;
      meter_peak = 0;
    }
  } else {
    meter_samples = 0;
    meter_energy = 0;
    meter_peak = 0;
    last_meter = millis();
  }
  perf_stack(PerfTask::LOOP);
#ifdef SLATE_PCB
  digitalWrite(LED_STATUS, (millis() / 500) % 2 ? HIGH : LOW);
#endif
  delay(20);
}
#endif

#endif
