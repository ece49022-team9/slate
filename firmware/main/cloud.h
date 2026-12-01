#pragma once
#include <stddef.h>
#include <stdint.h>
#include <ArduinoJson.h>
#include "slate_state.h"

void cloud_start();
void cloud_provision(const char* line);
void cloud_state(SlateState state);
void cloud_audio(const int16_t* samples, size_t count);

void cloud_toggle_live();
void cloud_stop_speech();
void cloud_hang_up();
void cloud_answer_approval(bool approve);
bool cloud_approval_pending();
bool cloud_live();
bool cloud_recording();
void cloud_health(JsonDocument& receipt);
