#pragma once
#include <stddef.h>
#include <stdint.h>
#include "board.h"
#include "slate_state.h"

constexpr size_t MIC_FRAME_SAMPLES = 320;
constexpr size_t MIC_BUFFER_SAMPLES = 16000;
#ifdef SLATE_BOARD_S3
constexpr unsigned MIC_GAIN = 4;
#else
constexpr unsigned MIC_GAIN = 1;
#endif

enum class MicChannel : uint8_t { LEFT, RIGHT, MIX };

void mic_start();
bool mic_configure(MicChannel channel);
MicChannel mic_channel();
void mic_set_state(SlateState state);
bool mic_submit(const int16_t* stereo, size_t frames);
size_t mic_read(int16_t* mono, size_t capacity);
size_t mic_buffered();
