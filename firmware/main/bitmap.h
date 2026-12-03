#pragma once
#include <ArduinoJson.h>
#include <stddef.h>
#include <stdint.h>
#include "bitmap_slots.h"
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

bool bitmap_chunk_parse(JsonVariantConst message, BitmapChunk& chunk, char* why, size_t why_size);
bool bitmap_add(const BitmapChunk& chunk, char* why, size_t why_size);
bool bitmap_attach(CardImage& image, char* why, size_t why_size);
void bitmap_reset();
uint32_t bitmap_crc32(const uint8_t* data, size_t size);
