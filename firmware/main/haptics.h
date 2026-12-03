#pragma once
#include <stdint.h>
#include "slate_state.h"

enum class HapticCue : uint8_t {
  PRESS,
  HOLD,
  RELEASE,
  MUTE_ON,
  MUTE_OFF,
  APPROVE_READY,
  APPROVED,
  DECLINED,
  POWER_COUNTDOWN,
  COMPLETED,
  NOTIFICATION,
  FAILED
};

struct HapticPattern {
  uint8_t effects[3];
};

HapticPattern haptic_pattern(HapticCue cue);
void haptics_start();
void haptics_set_state(SlateState s);
void haptics_cue(HapticCue cue);
