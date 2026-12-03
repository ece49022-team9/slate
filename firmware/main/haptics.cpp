#include "console.h"
#include "Arduino.h"
#include <Wire.h>
#include "Adafruit_DRV2605.h"

#include "board.h"
#include "haptics.h"

static Adafruit_DRV2605 drv;
static bool haptics_ok = false;

static void haptic_play(uint8_t effect) {
  if (!haptics_ok) return;
  drv.setWaveform(0, effect);
  drv.setWaveform(1, 0);
  drv.go();
}

void haptics_start() {
#ifdef SLATE_BOARD_S3
  pinMode(FUTURE_HAPTICS_EN, OUTPUT);
  digitalWrite(FUTURE_HAPTICS_EN, HIGH);
  delay(1);
#endif
  Wire.begin(POWER_SDA, POWER_SCL);
  if (!drv.begin()) {
    console_line("[haptics] DRV2605 not found, haptics disabled");
    return;
  }
  drv.selectLibrary(1);
  drv.setMode(DRV2605_MODE_INTTRIG);
  haptics_ok = true;
  console_line("[haptics] ok");
}

HapticPattern haptic_pattern(HapticCue cue) {
  switch (cue) {
    case HapticCue::PRESS: return {{24, 0, 0}};
    case HapticCue::HOLD: return {{1, 0, 0}};
    case HapticCue::RELEASE: return {{7, 0, 0}};
    case HapticCue::MUTE_ON: return {{1, 24, 0}};
    case HapticCue::MUTE_OFF: return {{24, 1, 0}};
    case HapticCue::APPROVE_READY: return {{12, 0, 0}};
    case HapticCue::APPROVED: return {{47, 0, 0}};
    case HapticCue::DECLINED: return {{10, 0, 0}};
    case HapticCue::POWER_COUNTDOWN: return {{14, 0, 0}};
    case HapticCue::COMPLETED: return {{84, 0, 0}};
    case HapticCue::NOTIFICATION: return {{58, 0, 0}};
    case HapticCue::FAILED: return {{10, 10, 0}};
  }
  return {{0, 0, 0}};
}

void haptics_cue(HapticCue cue) {
  if (!haptics_ok) return;
  HapticPattern pattern = haptic_pattern(cue);
  uint8_t slot = 0;
  for (uint8_t effect : pattern.effects) {
    if (!effect) break;
    drv.setWaveform(slot++, effect);
  }
  drv.setWaveform(slot, 0);
  drv.go();
}

void haptics_set_state(SlateState s) {
  switch (s) {
    case SLATE_LISTEN:  haptic_play(1);  break;
    case SLATE_MUTE:    haptic_play(10); break;
    case SLATE_RESPOND: haptic_play(7);  break;
    case SLATE_ERROR:   haptic_play(14); break;
    case SLATE_FOLLOW:  haptic_play(26); break;
    default: break;
  }
}
