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
