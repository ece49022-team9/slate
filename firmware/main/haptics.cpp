#include <Arduino.h>
#include <atomic>
#include "board.h"
#include "cloud.h"
#include "haptics.h"

#ifndef HAPTICS_ENABLED
#define HAPTICS_ENABLED 0
#endif

#if HAPTICS_ENABLED
#include <Wire.h>
#include "Adafruit_DRV2605.h"

// ERM library 1 effect per SlateState; 0 is silent. Conversation states stay silent.
static constexpr uint8_t STATE_EFFECT[] = {
    0,   // IDLE
    0,   // LISTEN
    10,  // MUTE: double click
    0,   // TRANSCRIBE
    0,   // RESPOND
    14,  // ERROR: strong buzz
};
static_assert(sizeof(STATE_EFFECT) == SLATE_ERROR + 1, "one effect per state");

static Adafruit_DRV2605 drv;
static bool ready = false;
static bool playing = false;
static bool in_tail = false;
static uint32_t busy_at = 0;
static std::atomic<uint8_t> pending{0};

static bool conversation_active() {
  SlateState s = slate_get_state();
  return s == SLATE_LISTEN || s == SLATE_TRANSCRIBE || s == SLATE_RESPOND || cloud_live();
}

void haptics_start() {
  pinMode(HAPTICS_EN, OUTPUT);
  digitalWrite(HAPTICS_EN, HIGH);
  delay(1);  // DRV2605L needs 250 us after EN before I2C.
  if (!Wire.begin(HAPTICS_SDA, HAPTICS_SCL)) {
    Serial.println("slate.haptics: I2C init failed; disabled");
    digitalWrite(HAPTICS_EN, LOW);
    return;
  }
  Wire.setTimeOut(20);
  if (!drv.begin(&Wire)) {
    Serial.println("slate.haptics: DRV2605 not found; disabled");
    digitalWrite(HAPTICS_EN, LOW);
    return;
  }
  drv.useERM();
  drv.selectLibrary(1);
  drv.setMode(DRV2605_MODE_INTTRIG);
  ready = true;
  Serial.println("slate.haptics: ok");
}

void haptics_set_state(SlateState s) {
  if (s <= SLATE_ERROR && STATE_EFFECT[s]) pending.store(STATE_EFFECT[s]);
}

bool haptics_request(uint8_t effect) {
  if (!ready || effect == 0 || effect > 123 || conversation_active()) return false;
  pending.store(effect);
  return true;
}

void haptics_update(bool audio_busy) {
  if (!ready) return;
  uint32_t now = millis();
  if (audio_busy || conversation_active()) {
    pending.store(0);  // Dropped, not replayed after the conversation.
    if (playing) drv.stop();
    playing = false;
    in_tail = true;
    busy_at = now;
    return;
  }
  if (in_tail) {
    if (uint32_t(now - busy_at) < HAPTICS_QUIET_TAIL_MS) return;  // Cues wait out the tail.
    in_tail = false;
  }
  uint8_t effect = pending.exchange(0);
  if (!effect) return;
  drv.setWaveform(0, effect);
  drv.setWaveform(1, 0);
  drv.go();
  playing = true;
}

void haptics_stop() {
  if (!ready) return;
  drv.stop();
  drv.writeRegister8(DRV2605_REG_MODE, 0x40);  // Standby.
  digitalWrite(HAPTICS_EN, LOW);
  ready = playing = false;
}
#else
void haptics_start() {}
void haptics_set_state(SlateState) {}
bool haptics_request(uint8_t) { return false; }
void haptics_update(bool) {}
void haptics_stop() {}
#endif
