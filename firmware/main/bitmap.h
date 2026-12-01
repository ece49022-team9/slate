#pragma once
#include <ArduinoJson.h>
#include <stddef.h>
#include <stdint.h>
#include "display_card.h"

constexpr unsigned BITMAP_CHUNK = 4096;
constexpr unsigned BITMAP_CHUNKS = 8;
constexpr size_t BITMAP_FRAME_LIMIT = 6144;
constexpr unsigned BITMAP_SLOTS = 3;

struct BitmapChunk {
  char id[17];
  uint8_t index;
  uint8_t count;
  uint16_t size;
  uint8_t bytes[BITMAP_CHUNK];
};

struct BitmapView {
  uint16_t w;
  uint16_t h;
  uint16_t colors;
  uint8_t frames;
  const uint16_t* palette;
  const uint8_t* indices;
};

bool bitmap_chunk_parse(JsonVariantConst message, BitmapChunk& chunk, char* why, size_t why_size);
bool bitmap_add(const BitmapChunk& chunk, char* why, size_t why_size);
bool bitmap_attach(CardImage& image, char* why, size_t why_size);
void bitmap_reset();
void bitmap_hold(int slot);
bool bitmap_view(uint8_t slot, uint32_t generation, BitmapView& view);
uint32_t bitmap_crc32(const uint8_t* data, size_t size);
