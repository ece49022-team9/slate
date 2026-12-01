#pragma once
#include <stdint.h>
#include "turn_machine.h"

enum SlateState : uint8_t {
  IDLE = 0,
  SLATE_LISTEN,
  SLATE_MUTE,
  SLATE_TRANSCRIBE,
  SLATE_RESPOND,
  SLATE_ERROR,
  SLATE_FOLLOW
};

void slate_start();
bool slate_request_state(SlateState state);
bool slate_request_state_unless_muted(SlateState state);
bool slate_event(TurnEvent event);
void slate_audio_level(float level_db);
SlateState slate_get_state();
TurnState slate_turn_state();
TurnOrigin slate_turn_origin();
bool slate_wake_armed();
bool slate_turn_held();
bool slate_turn_heard();
bool slate_turn_muted();
bool slate_take_preroll();
bool slate_take_release_tail();
