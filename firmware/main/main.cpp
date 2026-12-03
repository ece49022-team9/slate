#ifndef SLATE_BRINGUP
#include <Arduino.h>
#include <atomic>
#include <math.h>
#include <string.h>
#include "console.h"
#include "esp_heap_caps.h"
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
#ifdef SLATE_WAKE
#include "wake.h"
#endif
#ifdef SLATE_HAPTICS
#include "haptics.h"
#endif
#ifdef SLATE_TFT
#include <WiFi.h>
#endif
#ifdef SLATE_DISPLAY_FIXTURES
#include <ArduinoJson.h>
#include "display_fixture.h"
#endif

static std::atomic<bool> speaker_test_running{false};
#ifdef SLATE_BOARD_S3
[[maybe_unused]] static constexpr size_t PREROLL_FRAMES = 15;
#else
[[maybe_unused]] static constexpr size_t PREROLL_FRAMES = 5;
#endif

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

static std::atomic<bool> echo_running{false};

static void play_echo_tones(void*) {
  static const int16_t levels[] = {2000, 8000, 20000};
  int16_t buffer[256];
  vTaskDelay(pdMS_TO_TICKS(1000));
  for (int16_t amplitude : levels) {
    console_printf("slate.echo: tone %d starts at %lu ms\n", amplitude,
                   static_cast<unsigned long>(millis()));
    const int samples = SPEAKER_RATE / 2;
    for (int i = 0; i < samples; i += 128) {
      for (int j = 0; j < 128; ++j) {
        int16_t sample = int16_t(sinf(2.0f * float(M_PI) * 1000.0f * float(i + j) / SPEAKER_RATE) * amplitude);
        buffer[j * 2] = sample;
        buffer[j * 2 + 1] = sample;
      }
      speaker_write(reinterpret_cast<const uint8_t*>(buffer), sizeof(buffer));
    }
    vTaskDelay(pdMS_TO_TICKS(1000));
  }
  console_line("slate.echo: done");
  echo_running.store(false);
  vTaskDelete(nullptr);
}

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
  pinMode(LED_STATUS, OUTPUT);
#ifdef SLATE_HAPTICS
  haptics_start();
  console_printf("slate.boot: PCB image, status LED on GPIO%d shows mute and listening; "
                "power latch %s, haptics on\n", LED_STATUS, POWER_ENABLED ? "on" : "off");
#else
  pinMode(FUTURE_HAPTICS_EN, OUTPUT);
  digitalWrite(FUTURE_HAPTICS_EN, LOW);
  console_printf("slate.boot: PCB image, status LED on GPIO%d shows mute and listening; "
                "power latch %s, haptics off\n", LED_STATUS, POWER_ENABLED ? "on" : "off");
#endif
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
#if defined(SLATE_PCB) && !POWER_ENABLED
  pinMode(POWER_SENSE, INPUT_PULLUP);
#endif
#ifdef SLATE_TFT
  console_line("slate.boot: Send 0-6 to change state, l/r/m to pick a mic, a/x to stream audio, t to test speaker, e to measure speaker echo at the mic, p/h/j/d for button press/hold/release/double, c to toggle a live call, y or n to answer an approval, z to clear the display, b for TFT color bars, k for the next TFT SPI clock, u to turn the TFT upside down, v to send the screen as an image"
#ifdef SLATE_WAKE
               ", w to toggle the wake word, q to toggle wake word test mode"
#endif
  );
#else
  console_printf("slate.boot: OLED on CLK=%d MOSI=%d CS=%d DC=%d RESET=%d at %u Hz\n",
                OLED_CLK, OLED_DATA, OLED_CS, OLED_DC, OLED_RESET, OLED_SPI_HZ);
  console_line("slate.boot: Send 0-6 to change state, l/r/m to pick a mic, a/x to stream audio, t to test speaker, e to measure speaker echo at the mic, p/h/j/d for button press/hold/release/double, c to toggle a live call, y or n to answer an approval, z to clear the display");
#endif
  console_line("slate.state: 0");
}

#ifdef SLATE_PCB
static bool status_led(TurnState state, uint32_t now) {
  if (state == TurnState::MUTED) return true;
  if (state == TurnState::LISTENING || state == TurnState::LIVE) return (now / 100) % 2;
  if (state == TurnState::FOLLOW_UP) return (now / 250) % 2;
  return now % 2000 < 80;
}
#endif

static bool power_spoke = false;

static void read_buttons() {
  uint32_t now = millis();
  TurnEvent event;
  (void)now;
  (void)event;
#ifdef SLATE_BOARD_S3
  static ButtonGesture boot;
  static bool setup_fired = false;
  if (boot.step(digitalRead(CONSOLE_BOOT) == LOW, now, event)) {
    console_printf("slate.button: boot %s\n", turn_event_name(event));
    if (!(setup_fired && event == TurnEvent::RELEASE)) slate_event(event);
  }
  static bool setup_warned = false;
  if (!boot.down()) setup_fired = setup_warned = false;
  if (boot.down() && !setup_warned && boot.held_ms(now) >= SETUP_HOLD_MS - 2000 &&
      !slate_turn_heard() && !cloud_approval_pending()) {
    setup_warned = true;
    display_set_hint(DisplayHint::SETUP);
    console_line("slate.button: keep holding BOOT 2 more seconds to reopen setup");
  }
  if (boot.down() && !setup_fired && boot.held_ms(now) >= SETUP_HOLD_MS && !slate_turn_heard() &&
      !cloud_approval_pending()) {
    setup_fired = true;
    console_line("slate.button: boot held 5 s without speech; reopening setup");
    slate_event(TurnEvent::RELEASE);
    cloud_provision("setup");
  }
#endif
#if POWER_ENABLED
  static ButtonGesture power;
  static uint32_t countdown_second = 0;
  if (!power.down()) power_spoke = false;
  else if (slate_turn_heard() && slate_turn_state() == TurnState::LISTENING) power_spoke = true;
  if (power.step(power_button_down(), now, event)) {
    console_printf("slate.button: power %s\n", turn_event_name(event));
    slate_event(event);
  }
  uint32_t held = power.held_ms(now);
  bool counting = power.down() && held >= POWER_COUNTDOWN_MS && !power_spoke &&
                  !cloud_approval_pending();
  if (!counting) {
    countdown_second = 0;
  } else if (held / 1000 != countdown_second) {
    if (!countdown_second) slate_event(TurnEvent::RELEASE);
    countdown_second = held / 1000;
    console_printf("slate.power: turning off in %lu s unless released\n",
                   static_cast<unsigned long>((POWER_OFF_HOLD_MS - held + 999) / 1000));
    display_set_hint(DisplayHint::POWER_OFF);
#ifdef SLATE_HAPTICS
    haptics_cue(HapticCue::POWER_COUNTDOWN);
#endif
  }
#elif defined(SLATE_PCB)
  static ButtonGesture border;
  static bool border_setup_fired = false;
  static bool border_setup_warned = false;
  static bool border_double_pending = false;
  static bool border_triple_armed = false;
  static uint32_t border_double_at = 0;
  static constexpr uint32_t TRIPLE_WINDOW_MS = 350;
  if (border.step(digitalRead(POWER_SENSE) == LOW, now, event)) {
    console_printf("slate.button: power %s\n", turn_event_name(event));
    if (event == TurnEvent::DOUBLE) {
      border_double_pending = true;
      border_triple_armed = false;
      border_double_at = now;
    } else if (border_double_pending && !border_triple_armed && event == TurnEvent::DOWN &&
               uint32_t(now - border_double_at) <= TRIPLE_WINDOW_MS) {
      border_triple_armed = true;
    } else if (border_double_pending && border_triple_armed && event == TurnEvent::PRESS) {
      border_double_pending = false;
      border_triple_armed = false;
      console_line("slate.button: power TRIPLE -> live call");
      cloud_toggle_live();
    } else {
      if (border_double_pending) {
        border_double_pending = false;
        border_triple_armed = false;
        slate_event(TurnEvent::DOUBLE);
      }
      if (!(border_setup_fired && event == TurnEvent::RELEASE)) slate_event(event);
    }
  } else if (border_double_pending && !border_triple_armed &&
             uint32_t(now - border_double_at) >= TRIPLE_WINDOW_MS) {
    border_double_pending = false;
    slate_event(TurnEvent::DOUBLE);
  }
  if (!border.down()) border_setup_fired = border_setup_warned = false;
  if (border.down() && !border_setup_warned && border.held_ms(now) >= SETUP_HOLD_MS - 2000 &&
      !slate_turn_heard() && !cloud_approval_pending()) {
    border_setup_warned = true;
    display_set_hint(DisplayHint::SETUP);
    console_line("slate.button: keep holding 2 more seconds to reopen setup");
  }
  if (border.down() && !border_setup_fired && border.held_ms(now) >= SETUP_HOLD_MS &&
      !slate_turn_heard() && !cloud_approval_pending()) {
    border_setup_fired = true;
    console_line("slate.button: border switch held 5 s without speech; reopening setup");
    slate_event(TurnEvent::RELEASE);
    cloud_provision("setup");
  }
#endif
}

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
  power_set_talking(power_spoke);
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
        } else if (command_kind == '!') {
          console_line("slate.setup: error length");
        } else {
          console_line(command_kind == '@' ? "slate.device.error: command too long"
                                              : "slate.net: provisioning command too long");
        }
        memset(command, 0, sizeof(command));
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
    } else if (key >= '0' && key <= '6') {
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
    } else if (key == 'e' && slate_get_state() == IDLE && !echo_running.exchange(true)) {
      mic_set_state(SLATE_LISTEN);
      if (xTaskCreate(play_echo_tones, "echo-test", 4096, nullptr, 5, nullptr) != pdPASS) {
        echo_running.store(false);
        mic_set_state(IDLE);
        console_line("slate.echo: could not start");
      } else {
        console_line("slate.echo: measuring how loud the speaker is at the mic");
      }
    } else if (key == 'p' || key == 'h' || key == 'j' || key == 'd') {
      TurnEvent event = key == 'p'   ? TurnEvent::PRESS
                        : key == 'h' ? TurnEvent::HOLD
                        : key == 'j' ? TurnEvent::RELEASE
                                     : TurnEvent::DOUBLE;
      console_printf("slate.button: serial %s\n", turn_event_name(event));
      slate_event(event);
    } else if (key == 'c') {
      cloud_toggle_live();
    } else if (key == 'y' || key == 'n') {
      cloud_answer_approval(key == 'y');
#ifdef SLATE_WAKE
    } else if (key == 'w') {
      wake_toggle();
    } else if (key == 'q') {
      wake_toggle_test();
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
  power_take_press();
  read_buttons();
  static bool echo_was_running = false;
  if (echo_running.load()) {
    echo_was_running = true;
    int16_t samples[MIC_FRAME_SAMPLES];
    size_t count;
    while ((count = mic_read(samples, MIC_FRAME_SAMPLES)) > 0) {
      console_printf("slate.echo: t=%lu level_db=%.1f playing=%d\n",
                     static_cast<unsigned long>(millis()), turn_level_db(samples, count),
                     int(speaker_playing()));
    }
  } else if (echo_was_running) {
    echo_was_running = false;
    mic_set_state(slate_get_state());
  }
  SlateState state = slate_get_state();
  if (state != reported_state) {
    console_printf("slate.state: %u\n", static_cast<unsigned>(state));
    reported_state = state;
  }
  static int16_t (*preroll)[MIC_FRAME_SAMPLES] = nullptr;
  if (!preroll) {
    preroll = static_cast<int16_t (*)[MIC_FRAME_SAMPLES]>(heap_caps_malloc(
        sizeof(int16_t) * MIC_FRAME_SAMPLES * PREROLL_FRAMES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
    if (!preroll) {
      preroll = static_cast<int16_t (*)[MIC_FRAME_SAMPLES]>(
          heap_caps_malloc(sizeof(int16_t) * MIC_FRAME_SAMPLES * PREROLL_FRAMES, MALLOC_CAP_8BIT));
    }
    configASSERT(preroll);
  }
  static size_t preroll_count[PREROLL_FRAMES];
  static size_t preroll_head, preroll_used;
  if (slate_take_preroll()) {
    size_t start = (preroll_head + PREROLL_FRAMES - preroll_used) % PREROLL_FRAMES;
    for (size_t i = 0; i < preroll_used; ++i) {
      size_t index = (start + i) % PREROLL_FRAMES;
      cloud_audio(preroll[index], preroll_count[index]);
    }
    console_printf("slate.turn: sent %u ms of audio from before speech started\n",
                   unsigned(preroll_used * MIC_FRAME_SAMPLES * 1000 / MIC_SAMPLE_HZ));
    preroll_used = 0;
  }
  if (state != SLATE_FOLLOW) preroll_used = 0;
  if ((cloud_live() && state != SLATE_MUTE) || state == SLATE_LISTEN || state == SLATE_FOLLOW ||
      (state == SLATE_TRANSCRIBE && cloud_recording())) {
    int16_t samples[MIC_FRAME_SAMPLES];
    size_t count;
    while ((count = mic_read(samples, MIC_FRAME_SAMPLES)) > 0) {
      if (state == SLATE_LISTEN || state == SLATE_FOLLOW) {
        slate_audio_level(turn_level_db(samples, count));
      }
      if (state == SLATE_FOLLOW) {
        memcpy(preroll[preroll_head], samples, count * sizeof(int16_t));
        preroll_count[preroll_head] = count;
        preroll_head = (preroll_head + 1) % PREROLL_FRAMES;
        if (preroll_used < PREROLL_FRAMES) ++preroll_used;
        continue;
      }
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
  digitalWrite(LED_STATUS, status_led(slate_turn_state(), millis()) ? HIGH : LOW);
#endif
  delay(20);
}
#endif

#endif
