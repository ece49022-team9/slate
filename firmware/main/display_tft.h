#pragma once
#include <stdint.h>
#include "display.h"
#include "display_card.h"

struct TftBox {
  int16_t x0;
  int16_t y0;
  int16_t x1;
  int16_t y1;
};

struct TftText {
  TftBox ink;
  TftBox frame;
  bool framed;
};

void display_pin_level(int level);
unsigned display_tft_overflows();
unsigned display_tft_texts(TftText* out, unsigned limit);
unsigned display_tft_items();
