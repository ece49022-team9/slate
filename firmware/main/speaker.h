#pragma once

#include <stddef.h>
#include <stdint.h>

constexpr int SPEAKER_RATE = 16000;
constexpr uint32_t SPEAKER_TAIL_MS = 60;
constexpr int SPEAKER_TEST_HZ = 440;
constexpr int SPEAKER_TEST_AMPLITUDE = 2000;
constexpr int SPEAKER_TEST_MS = 500;

void speaker_start();
bool speaker_ready();
unsigned speaker_buffer_ms();
bool speaker_playing();

size_t speaker_write(const uint8_t* data, size_t bytes);
void speaker_play(const uint8_t* pcm, size_t bytes);
void speaker_flush();
void speaker_set_volume(uint8_t percent);
uint8_t speaker_volume();
uint32_t speaker_queued();
uint32_t speaker_played();
uint32_t speaker_lost();

bool speaker_stop();
void speaker_test();
