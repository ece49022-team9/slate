#pragma once
#include <stdint.h>
#include "slate_state.h"

// DRV2605L ERM haptics on the shared I2C bus. Off unless HAPTICS_ENABLED.

constexpr uint32_t HAPTICS_QUIET_TAIL_MS = 500;

void haptics_start();                  // setup(), after power_start().
void haptics_set_state(SlateState s);  // Any task; only records the cue.
bool haptics_request(uint8_t effect);  // Any task; false if disabled or in a conversation.
void haptics_update(bool audio_busy);  // loop() only; all I2C happens here.
void haptics_stop();                   // Shutdown, from loop().
