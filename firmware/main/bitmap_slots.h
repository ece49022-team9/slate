#pragma once
#include <stdint.h>

struct BitmapView {
  uint16_t w;
  uint16_t h;
  uint16_t colors;
  uint8_t frames;
  const uint16_t* palette;
  const uint8_t* indices;
};

void bitmap_hold(int slot);
bool bitmap_view(uint8_t slot, uint32_t generation, BitmapView& view);
