#pragma once
#include <ArduinoJson.h>
#include <stddef.h>
#include "display_card.h"

constexpr size_t CARD_FRAME_LIMIT = 1024;
constexpr size_t VISUAL_FRAME_LIMIT = 4096;
constexpr size_t GLANCE_TZ_LIMIT = 48;

enum class CardVerdict : uint8_t { SHOW, CANCEL_TIMER, REJECT };

struct GlanceUpdate {
  DisplayGlance glance;
  uint32_t ttl_s;
  char tz[GLANCE_TZ_LIMIT + 1];
};

CardVerdict card_parse(JsonVariantConst message, DisplayCard& card, char* why, size_t why_size);
bool glance_parse(JsonVariantConst message, GlanceUpdate& update, char* why, size_t why_size);
size_t card_frame_limit(JsonVariantConst message);
bool label_parse(JsonVariantConst value, size_t limit, char* out, size_t out_size);
