#pragma once
#include <stdint.h>
#include "slate_state.h"

#ifdef SLATE_TFT
constexpr unsigned DISPLAY_WIDTH = 320;
constexpr unsigned DISPLAY_HEIGHT = 240;
constexpr unsigned DISPLAY_ORB_SPAN = 184;
#else
constexpr unsigned DISPLAY_WIDTH = 128;
constexpr unsigned DISPLAY_HEIGHT = 128;
constexpr unsigned DISPLAY_ORB_SPAN = 128;
#endif
constexpr unsigned DISPLAY_PIXELS = DISPLAY_WIDTH * DISPLAY_HEIGHT;
constexpr unsigned DISPLAY_ORB_PIXELS = DISPLAY_ORB_SPAN * DISPLAY_ORB_SPAN;

struct DisplayConfig {
  bool custom;
  uint32_t color;
  float radius;
  char text[65];
  unsigned revision;
};

struct DisplayRect {
  uint16_t x;
  uint16_t y;
  uint16_t width;
  uint16_t height;
};

void display_set_state(SlateState state);
SlateState display_get_state();
unsigned display_revision();
void display_submit_audio(float rms);
bool display_set_orb(uint32_t color, float radius);
void display_set_text(const char* text);
void display_reset_orb();
void display_snapshot(DisplayConfig& config);
unsigned display_render(SlateState state, uint32_t frame, uint16_t* pixels, bool full,
                        DisplayRect* changed);
