#include <ArduinoJson.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>
#include "bitmap.h"
#include "display.h"
#include "display_card.h"
#include "card_parse.h"
#include "display_fixture.h"
#include "display_tft.h"

static uint16_t pixels[DISPLAY_PIXELS];

static void put32(uint32_t value) { std::fwrite(&value, 4, 1, stdout); }

int main() {
  std::string line;
  DisplayRect changed[DISPLAY_RECTS];
  while (std::getline(std::cin, line)) {
    JsonDocument doc;
    if (deserializeJson(doc, line)) {
      std::fprintf(stderr, "harness: bad json\n");
      return 1;
    }
    const char* op = doc["op"] | "";
    if (!std::strcmp(op, "set")) {
      display_fixture(doc);
      continue;
    }
    if (!std::strcmp(op, "pin_ms")) {
      display_pin_ms(doc["ms"] | int64_t(0));
      continue;
    }
    if (!std::strcmp(op, "outcome")) {
      const char* kind = doc["kind"] | "none";
      TurnOutcome outcome = TurnOutcome::NONE;
      if (!std::strcmp(kind, "completed")) outcome = TurnOutcome::COMPLETED;
      if (!std::strcmp(kind, "unsuccessful")) outcome = TurnOutcome::UNSUCCESSFUL;
      if (!std::strcmp(kind, "unable_to_continue")) outcome = TurnOutcome::UNABLE_TO_CONTINUE;
      if (!std::strcmp(kind, "interrupted")) outcome = TurnOutcome::INTERRUPTED;
      display_set_outcome(outcome);
      continue;
    }
    if (!std::strcmp(op, "note")) {
      display_set_text(doc["text"] | "");
      continue;
    }
    if (!std::strcmp(op, "clear")) {
      display_clear();
      continue;
    }
    if (!std::strcmp(op, "state")) {
      display_set_state(SlateState(doc["state"] | 0));
      continue;
    }
    if (!std::strcmp(op, "follow")) {
      display_set_follow(doc["window_ms"] | 0u);
      continue;
    }
    if (!std::strcmp(op, "hint")) {
      display_set_hint(DisplayHint(doc["hint"] | 0));
      continue;
    }
    if (!std::strcmp(op, "bitmap")) {
      static BitmapChunk chunk;
      char why[64] = "";
      if (!bitmap_chunk_parse(doc["message"], chunk, why, sizeof(why)) ||
          !bitmap_add(chunk, why, sizeof(why))) {
        std::fprintf(stderr, "harness: bitmap chunk refused: %s\n", why);
      }
      continue;
    }
    if (!std::strcmp(op, "parse")) {
      JsonVariantConst message = doc["message"];
      char why[64] = "";
      uint32_t verdict = 2;
      std::string raw;
      serializeJson(message, raw);
      const bool chunk = !std::strcmp(message["type"] | "", "bitmap");
      const bool glance = !std::strcmp(message["type"] | "", "glance");
      const size_t limit = chunk    ? BITMAP_FRAME_LIMIT
                           : glance ? CARD_FRAME_LIMIT
                                    : card_frame_limit(message);
      if (raw.size() > limit) {
        verdict = 2;
      } else if (chunk) {
        static BitmapChunk parsed;
        verdict = bitmap_chunk_parse(message, parsed, why, sizeof(why)) ? 0 : 2;
      } else if (!std::strcmp(message["type"] | "", "glance")) {
        GlanceUpdate update;
        verdict = glance_parse(message, update, why, sizeof(why)) ? 0 : 2;
        if (!verdict) display_set_glance(update.glance, update.ttl_s);
      } else {
        DisplayCard card;
        CardVerdict result = card_parse(message, card, why, sizeof(why));
        verdict = uint32_t(result);
        if (result == CardVerdict::SHOW && card.kind == CardKind::IMAGE &&
            !bitmap_attach(card.image, why, sizeof(why))) {
        } else if (result == CardVerdict::SHOW) {
          display_set_card(card);
        }
        if (result == CardVerdict::CANCEL_TIMER) display_cancel_timer();
      }
      put32(verdict);
      put32(uint32_t(std::strlen(why)));
      std::fwrite(why, 1, std::strlen(why), stdout);
      std::fflush(stdout);
      continue;
    }
    if (!std::strcmp(op, "render")) {
      unsigned count = display_render(display_get_state(), doc["frame"] | 0u, pixels,
                                      doc["full"] | false, changed);
      std::fwrite(pixels, sizeof(uint16_t), DISPLAY_PIXELS, stdout);
      put32(count);
      for (unsigned i = 0; i < count; ++i) {
        put32(changed[i].x | (uint32_t(changed[i].y) << 16));
        put32(changed[i].width | (uint32_t(changed[i].height) << 16));
      }
      TftText texts[128];
      unsigned found = display_tft_texts(texts, 128);
      put32(found);
      for (unsigned i = 0; i < found; ++i) {
        const TftText& t = texts[i];
        int16_t values[9] = {t.ink.x0, t.ink.y0, t.ink.x1, t.ink.y1, t.frame.x0, t.frame.y0,
                             t.frame.x1, t.frame.y1, int16_t(t.framed)};
        std::fwrite(values, sizeof(values), 1, stdout);
      }
      put32(display_tft_items());
      std::fflush(stdout);
    }
  }
  return 0;
}
