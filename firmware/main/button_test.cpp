#include <Arduino.h>
#include "board.h"

static constexpr uint32_t DEBOUNCE_MS = 25;
static constexpr uint32_t PULSE_MS = 250;
static constexpr uint32_t HEARTBEAT_MS = 2000;

static void set_leds(bool on) {
  digitalWrite(POWER_PGOOD, on ? LOW : HIGH);
  digitalWrite(LED_STATUS, on ? HIGH : LOW);
}

void setup() {
  Serial.begin(115200);
  pinMode(FUTURE_HAPTICS_EN, OUTPUT);
  digitalWrite(FUTURE_HAPTICS_EN, LOW);
  pinMode(SPEAKER_SD, OUTPUT);
  digitalWrite(SPEAKER_SD, LOW);
  pinMode(POWER_SENSE, INPUT_PULLUP);
  pinMode(CONSOLE_BOOT, INPUT_PULLUP);
  pinMode(POWER_PGOOD, INPUT);
  delay(5);
  int pgood_idle = digitalRead(POWER_PGOOD);
  digitalWrite(POWER_PGOOD, HIGH);
  pinMode(POWER_PGOOD, OUTPUT_OPEN_DRAIN);
  digitalWrite(POWER_PGOOD, HIGH);
  pinMode(LED_STATUS, OUTPUT);
  set_leds(true);
  delay(300);
  set_leds(false);
  delay(1500);
  Serial.printf("button_test: ready, GPIO%d edge button lights D5 on GPIO%d and D1 on GPIO%d\n",
                POWER_SENSE, POWER_PGOOD, LED_STATUS);
  Serial.printf("button_test: PGOOD idle level %d%s\n", pgood_idle,
                pgood_idle ? "" : ", charger already holds D5 on so watch D1");
}

void loop() {
  static bool stable = false, raw_last = false, boot_last = false;
  static uint32_t changed_at = 0, pressed_at = 0, pulse_until = 0, beat_at = 0;
  static unsigned presses = 0;
  uint32_t now = millis();
  bool raw = digitalRead(POWER_SENSE) == LOW;
  if (raw != raw_last) {
    raw_last = raw;
    changed_at = now;
  }
  if (raw != stable && now - changed_at >= DEBOUNCE_MS) {
    stable = raw;
    if (stable) {
      ++presses;
      pressed_at = now;
      pulse_until = now + PULSE_MS;
      Serial.printf("button_test: PRESS %u at %lu ms\n", presses, (unsigned long)now);
    } else {
      Serial.printf("button_test: RELEASE %u held %lu ms\n", presses,
                    (unsigned long)(now - pressed_at));
    }
  }
  bool boot = digitalRead(CONSOLE_BOOT) == LOW;
  if (boot != boot_last) {
    boot_last = boot;
    Serial.printf("button_test: BOOT %s\n", boot ? "down" : "up");
  }
  set_leds(stable || int32_t(pulse_until - now) > 0);
  if (now - beat_at >= HEARTBEAT_MS) {
    beat_at = now;
    Serial.printf("button_test: alive gpio2=%d presses=%u\n", digitalRead(POWER_SENSE), presses);
  }
  delay(1);
}
