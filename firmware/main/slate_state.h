#pragma once
#include <stdint.h>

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
bool slate_request_state_from(SlateState from, SlateState state);
bool slate_request_remote_state(SlateState state);
bool slate_request_state_unless_muted(SlateState state);
SlateState slate_get_state();
