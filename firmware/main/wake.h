#pragma once
#include <stddef.h>
#include <stdint.h>

void wake_start();
void wake_submit(const int16_t* stereo, size_t frames);
void wake_toggle();
void wake_toggle_test();
