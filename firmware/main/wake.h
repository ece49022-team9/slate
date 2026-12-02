#pragma once
#include <stddef.h>
#include <stdint.h>

void wake_start();
void wake_submit(const int16_t* stereo, size_t frames);
float wake_noise_floor_db();
void wake_toggle();
void wake_toggle_test();
void wake_toggle_trace(bool include_pcm);
