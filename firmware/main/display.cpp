#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <glcdfont.c>
#include "freertos/FreeRTOS.h"
#include "display.h"

static std::atomic<SlateState> current_state{SLATE_ERROR};
static std::atomic<unsigned> revision{0};
static std::atomic<unsigned> audio_level{0};
static portMUX_TYPE config_lock = portMUX_INITIALIZER_UNLOCKED;
static constexpr DisplayConfig resting{false, 0xffffff, 27.0f, "", 0};
static DisplayConfig config = resting;

bool display_set_orb(uint32_t color, float radius) {
  if (color > 0xffffff || !std::isfinite(radius) || radius < 10 || radius > 45) return false;
  portENTER_CRITICAL(&config_lock);
  config.custom = true;
  config.color = color;
  config.radius = radius;
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
  return true;
}

void display_reset_orb() {
  portENTER_CRITICAL(&config_lock);
  config.custom = resting.custom;
  config.color = resting.color;
  config.radius = resting.radius;
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
}

void display_set_text(const char* text) {
  portENTER_CRITICAL(&config_lock);
  std::strncpy(config.text, text, sizeof(config.text) - 1);
  config.text[sizeof(config.text) - 1] = 0;
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
}

void display_snapshot(DisplayConfig& value) {
  portENTER_CRITICAL(&config_lock);
  value = config;
  value.revision = revision.load();
  portEXIT_CRITICAL(&config_lock);
}

void display_set_state(SlateState state) {
  if (current_state.load() == state) return;
  audio_level.store(0);
  if (state == SLATE_LISTEN) {
    portENTER_CRITICAL(&config_lock);
    config = resting;
    portEXIT_CRITICAL(&config_lock);
  }
  current_state.store(state);
  revision.fetch_add(1);
}

SlateState display_get_state() { return current_state.load(); }
unsigned display_revision() { return revision.load(); }

void display_submit_audio(float rms) {
  unsigned target = rms > 60.0f ? std::min(1000u, unsigned((rms - 60.0f) * 5.0f)) : 0;
  unsigned previous = audio_level.load();
  audio_level.store(target > previous ? (3 * target + previous) / 4
                                      : (target + 7 * previous) / 8);
}

namespace {
struct Layout {
  unsigned center_x;
  unsigned center_y;
  unsigned text_center_y;
  unsigned orb_half;
  float orb_scale;
  unsigned text_top;
  unsigned text_rows;
  unsigned columns;
  unsigned lines;
  unsigned glyph;
  unsigned bottom;
  bool incremental;
};
#ifdef SLATE_TFT
constexpr Layout layout{159, 119, 91, DISPLAY_ORB_SPAN / 2, 1.3f, 184, 56, 26, 3, 2, 4, true};
#else
constexpr Layout layout{63, 63, 63, DISPLAY_ORB_SPAN / 2, 1.0f, 96, 32, 21, 4, 1, 0, false};
#endif
static_assert(layout.columns * layout.lines >= sizeof(DisplayConfig::text) - 1);
static_assert(layout.lines * 8 * layout.glyph + layout.bottom <= layout.text_rows);
static_assert(2 * (layout.center_x + 1) == DISPLAY_WIDTH);
static_assert(2 * (layout.center_y + 1) == DISPLAY_HEIGHT);
static_assert(layout.center_y + 1 >= layout.orb_half);
static_assert(layout.text_center_y + 1 >= layout.orb_half);
static_assert(layout.center_y + layout.orb_half < DISPLAY_HEIGHT);
static_assert(layout.text_top + layout.text_rows <= DISPLAY_HEIGHT);
static_assert(layout.columns * 6 * layout.glyph <= DISPLAY_WIDTH);
static_assert(!layout.incremental || layout.text_center_y + layout.orb_half < layout.text_top);
static_assert(layout.incremental || layout.text_center_y == layout.center_y);
static_assert(layout.center_x + layout.orb_half < DISPLAY_WIDTH);

struct Box {
  unsigned left;
  unsigned top;
  unsigned right;
  unsigned bottom;
};

Box orb_box(unsigned center_y, unsigned half) {
  return {layout.center_x + 1 - half, center_y + 1 - half, layout.center_x + 1 + half,
          center_y + 1 + half};
}
}

static void draw_orb(uint16_t* pixels, unsigned center_y, unsigned half, bool lit,
                     uint16_t color, float radius) {
  const unsigned mirror_x = 2 * layout.center_x + 1;
  const unsigned mirror_y = 2 * center_y + 1;
  const float middle_x = 0.5f * float(mirror_x);
  const float middle_y = 0.5f * float(mirror_y);
  const float core_radius = radius * layout.orb_scale;
  const float halo_radius = (radius + 12.0f) * layout.orb_scale;
  const float core_scale = 1.0f / (core_radius * core_radius);
  const float halo_scale = 1.0f / (halo_radius * halo_radius);
  for (unsigned y = center_y + 1 - half; y <= center_y; ++y) {
    float dy = float(y) - middle_y;
    for (unsigned x = layout.center_x + 1 - half; x <= layout.center_x; ++x) {
      uint16_t pixel = 0;
      if (lit) {
        float dx = float(x) - middle_x;
        float distance_squared = dx * dx + dy * dy;
        float core = std::max(0.0f, 1.0f - distance_squared * core_scale);
        float edge = std::min(1.0f, core * 4.0f);
        float halo = std::max(0.0f, 1.0f - distance_squared * halo_scale);
        float intensity = std::min(1.0f, edge * edge * (3.0f - 2.0f * edge) *
                                   (0.55f + 0.45f * core) + 0.18f * halo * halo);
        unsigned r = unsigned(float(color >> 11) * intensity + 0.5f);
        unsigned g = unsigned(float((color >> 5) & 63) * intensity + 0.5f);
        unsigned b = unsigned(float(color & 31) * intensity + 0.5f);
        pixel = (r << 11) | (g << 5) | b;
      }
      pixels[y * DISPLAY_WIDTH + x] = pixel;
      pixels[y * DISPLAY_WIDTH + mirror_x - x] = pixel;
      pixels[(mirror_y - y) * DISPLAY_WIDTH + x] = pixel;
      pixels[(mirror_y - y) * DISPLAY_WIDTH + mirror_x - x] = pixel;
    }
  }
}

static unsigned wrap_words(const char* text, unsigned* starts, unsigned* lengths) {
  const unsigned size = std::strlen(text);
  unsigned count = 0;
  unsigned i = 0;
  for (;;) {
    while (i < size && text[i] == ' ') ++i;
    if (i == size) return count;
    if (count == layout.lines) return 0;
    unsigned end = std::min(size, i + layout.columns);
    if (end < size && text[end] != ' ') {
      unsigned space = end;
      while (space > i && text[space] != ' ') --space;
      if (space > i) end = space;
    }
    unsigned last = end;
    while (last > i && text[last - 1] == ' ') --last;
    starts[count] = i;
    lengths[count++] = last - i;
    i = end;
  }
}

static unsigned wrap_hard(const char* text, unsigned* starts, unsigned* lengths) {
  const unsigned size = std::strlen(text);
  unsigned count = 0;
  for (unsigned i = 0; i < size && count < layout.lines; i += layout.columns) {
    starts[count] = i;
    lengths[count++] = std::min(layout.columns, size - i);
  }
  return count;
}

static void draw_text(uint16_t* pixels, const char* text) {
  std::fill_n(pixels + layout.text_top * DISPLAY_WIDTH, layout.text_rows * DISPLAY_WIDTH,
              uint16_t{0});
  unsigned starts[layout.lines];
  unsigned lengths[layout.lines];
  unsigned count = layout.incremental ? wrap_words(text, starts, lengths) : 0;
  if (!count) count = wrap_hard(text, starts, lengths);
  const unsigned cell_width = 6 * layout.glyph;
  const unsigned cell_height = 8 * layout.glyph;
  unsigned top = layout.text_top;
  if (layout.incremental) top += (layout.text_rows - layout.bottom - count * cell_height) / 2;
  for (unsigned line = 0; line < count; ++line) {
    unsigned left = 1;
    if (layout.incremental && lengths[line]) {
      left = (DISPLAY_WIDTH - (lengths[line] * cell_width - layout.glyph)) / 2;
    }
    for (unsigned i = 0; i < lengths[line]; ++i) {
      unsigned x = left + i * cell_width;
      unsigned y = top + line * cell_height;
      for (unsigned column = 0; column < 5; ++column) {
        uint8_t bits = font[uint8_t(text[starts[line] + i]) * 5 + column];
        for (unsigned row = 0; row < 8; ++row) {
          if (!(bits & (1 << row))) continue;
          for (unsigned dy = 0; dy < layout.glyph; ++dy) {
            uint16_t* start = pixels + (y + row * layout.glyph + dy) * DISPLAY_WIDTH + x +
                              column * layout.glyph;
            std::fill_n(start, layout.glyph, uint16_t{0xffff});
          }
        }
      }
    }
  }
}

unsigned display_render(SlateState state, uint32_t frame, uint16_t* pixels, bool full,
                        DisplayRect* changed) {
  static unsigned drawn_half = 0;
  static unsigned drawn_center = layout.center_y;
  static char drawn_text[sizeof(DisplayConfig::text)] = "";
  constexpr uint16_t colors[] = {0xffff, 0x07e0, 0x0000, 0x001f, 0xffe0, 0xf81f};
  DisplayConfig settings;
  display_snapshot(settings);
  const bool lit = static_cast<unsigned>(state) <= SLATE_ERROR && state != SLATE_MUTE;
  const char* text = lit ? settings.text : "";
  constexpr float tau = 6.283185307179586f;
  float level = state == SLATE_LISTEN ? audio_level.load() / 1000.0f : 0.0f;
  float radius = settings.radius + 5.0f * std::sin(tau * float(frame % 120) / 120.0f)
                 + 11.0f * level;
  uint16_t color = 0;
  if (lit) {
    color = state == SLATE_LISTEN
                ? (uint16_t(31.0f * level + 0.5f) << 11) | 0x07e0 |
                      uint16_t(31.0f * level + 0.5f)
                : colors[state];
    if (settings.custom) {
      color = ((settings.color >> 19) << 11) |
              (((settings.color >> 10) & 63) << 5) | ((settings.color >> 3) & 31);
    }
  }
  const unsigned center_y = text[0] ? layout.text_center_y : layout.center_y;
  const bool moved = !full && center_y != drawn_center;
  unsigned half = layout.orb_half;
  Box area = orb_box(center_y, half);
  if (full) std::fill_n(pixels, DISPLAY_PIXELS, uint16_t{0});
  if (layout.incremental) {
    unsigned needed = 0;
    if (lit) {
      needed = std::min(layout.orb_half,
                        unsigned(std::ceil((radius + 12.0f) * layout.orb_scale)) + 1);
    }
    half = full || moved ? needed : std::max(needed, drawn_half);
    area = orb_box(center_y, half);
    if (moved && drawn_half) {
      const Box old = orb_box(drawn_center, drawn_half);
      for (unsigned y = old.top; y < old.bottom; ++y) {
        std::fill(pixels + y * DISPLAY_WIDTH + old.left, pixels + y * DISPLAY_WIDTH + old.right,
                  uint16_t{0});
      }
      area = half ? Box{std::min(area.left, old.left), std::min(area.top, old.top),
                        std::max(area.right, old.right), std::max(area.bottom, old.bottom)}
                  : old;
    }
    drawn_half = needed;
  }
  const bool text_changed =
      (full || std::strcmp(text, drawn_text)) && (text[0] || layout.incremental);
  unsigned count = 0;
  if (layout.incremental && text_changed) draw_text(pixels, text);
  if (half) draw_orb(pixels, center_y, half, lit, color, radius);
  if (!layout.incremental && text_changed) draw_text(pixels, text);
  if (layout.incremental && text_changed) area.bottom = std::min(area.bottom, layout.text_top);
  if (area.left < area.right && area.top < area.bottom) {
    changed[count++] = {uint16_t(area.left), uint16_t(area.top), uint16_t(area.right - area.left),
                        uint16_t(area.bottom - area.top)};
  }
  if (text_changed) {
    changed[count++] = {0, uint16_t(layout.text_top), uint16_t(DISPLAY_WIDTH),
                        uint16_t(layout.text_rows)};
  }
  std::strcpy(drawn_text, text);
  drawn_center = center_y;
  if (!full) return count;
  changed[0] = {0, 0, uint16_t(DISPLAY_WIDTH), uint16_t(DISPLAY_HEIGHT)};
  return 1;
}
