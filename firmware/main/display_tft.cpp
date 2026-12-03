#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include "bitmap_slots.h"
#include "display_tft.h"
#include "tft_assets.h"
#if __has_include("esp_timer.h")
#include "esp_timer.h"
#define SLATE_HAS_ESP_TIMER 1
#endif
#if __has_include("esp_heap_caps.h")
#include "esp_heap_caps.h"
#define SLATE_HAS_HEAP_CAPS 1
#endif

namespace {

constexpr uint16_t rgb(uint32_t hex) {
  return uint16_t((((hex >> 19) & 31) << 11) | (((hex >> 10) & 63) << 5) | ((hex >> 3) & 31));
}

constexpr uint16_t BG = rgb(0x000000);
constexpr uint16_t SURFACE = rgb(0x12161D);
constexpr uint16_t SURFACE_LINE = rgb(0x232A35);
constexpr uint16_t TEXT = rgb(0xF2F4F7);
constexpr uint16_t TEXT2 = rgb(0xA3ACBA);
constexpr uint16_t TEXT3 = rgb(0x636D7C);
constexpr uint16_t IDLE_COLOR = rgb(0xE9EDF3);
constexpr uint16_t LISTEN_COLOR = rgb(0x2FD3E8);
constexpr uint16_t THINK_COLOR = rgb(0x9B7BFF);
constexpr uint16_t SPEAK_COLOR = rgb(0xFFC13B);
constexpr uint16_t FOLLOW_COLOR = rgb(0x8AB4FF);
constexpr uint16_t DONE_COLOR = rgb(0x3DDC84);
constexpr uint16_t FAIL_COLOR = rgb(0xFF5A5F);
constexpr uint16_t STUCK_COLOR = rgb(0xFF9F1C);
constexpr uint16_t INTERRUPT_COLOR = rgb(0x8C96A8);
constexpr uint16_t OFFLINE_COLOR = rgb(0x59616E);
constexpr uint16_t DANGER_BG = rgb(0x3A1215);
constexpr uint16_t TRACK = rgb(0x2A313C);
constexpr uint16_t WEATHER_COLORS[] = {rgb(0xFFC13B), rgb(0xD7DCE4), rgb(0x4FA3FF),
                                       rgb(0xE9EDF3), rgb(0xFFC13B), rgb(0xA3ACBA),
                                       rgb(0xF4E3A1)};

constexpr int W = int(DISPLAY_WIDTH);
constexpr int H = int(DISPLAY_HEIGHT);
constexpr int STATUS_H = 24;
constexpr int MARGIN = 8;
constexpr int STAGE_WORD_TOP = 226;
constexpr int STAGE_SUB_TOP = 250;
constexpr int SUB_STEP = 20;
constexpr int RAIL_WORD_X = 108;
constexpr int CARD_X = 8;
constexpr int CARD_Y = 128;
constexpr int CARD_W = 224;
constexpr int CARD_H = 184;
constexpr int GLANCE_X = 12;
constexpr int LIST_STEP = 48;
constexpr int STRIP_H = 26;
constexpr int STRIP_CARD_H = H - 30 - CARD_Y - 4;
constexpr int PAD = 12;
constexpr int RING = 3;
constexpr unsigned MAX_ITEMS = 112;
constexpr unsigned ARENA = 3072;
constexpr unsigned MAX_DIRTY = 2 * MAX_ITEMS;

struct OrbLayout {
  int cx;
  int cy;
  float scale;
  int cap;
  int eyes;
};

constexpr OrbLayout STAGE{119, 132, 1.3f, 77, 256};
constexpr OrbLayout RAIL{52, 75, 0.8f, 49, 320};

static_assert(STAGE.cy + 1 - STAGE.cap >= STATUS_H, "the stage orb box reaches the status bar");
static_assert(RAIL.cy + 1 - RAIL.cap >= STATUS_H, "the rail orb box reaches the status bar");
static_assert(RAIL.cy + 1 + RAIL.cap <= CARD_Y, "the header orb box reaches the card");
static_assert(RAIL.cx + 1 - RAIL.cap >= 0, "the header orb box leaves the screen");
static_assert(RAIL.cx + 1 + RAIL.cap <= RAIL_WORD_X, "the header orb box covers the word");
static_assert(STAGE.cy + 1 + STAGE.cap <= STAGE_WORD_TOP, "the stage orb box covers the word");
static_assert(STAGE.cx + 1 + STAGE.cap <= W, "the stage orb box leaves the screen");
static_assert(CARD_X + CARD_W <= W - MARGIN, "the card crosses the right margin");
static_assert(CARD_Y + CARD_H <= H - MARGIN, "the card crosses the bottom margin");
static_assert(CARD_Y + STRIP_CARD_H <= H - STRIP_H - 4, "the card reaches the offline strip");
static_assert(2 * STAGE.cap <= int(DISPLAY_ORB_SPAN), "DISPLAY_ORB_SPAN is smaller than the stage orb");

struct Look {
  const char* word;
  uint16_t color;
  uint16_t word_color;
  uint8_t eyes;
  bool sleeps;
};

const Look IDLE_LOOK{"READY", IDLE_COLOR, IDLE_COLOR, TFT_EYES_NEUTRAL, false};
const Look LISTEN_LOOK{"LISTENING", LISTEN_COLOR, LISTEN_COLOR, TFT_EYES_ATTENTIVE, false};
const Look THINK_LOOK{"THINKING", THINK_COLOR, THINK_COLOR, TFT_EYES_CURIOUS, false};
const Look SPEAK_LOOK{"SPEAKING", SPEAK_COLOR, SPEAK_COLOR, TFT_EYES_EXCITED, false};
const Look FOLLOW_LOOK{"GO AHEAD", FOLLOW_COLOR, FOLLOW_COLOR, TFT_EYES_ATTENTIVE, false};
const Look ERROR_LOOK{"ERROR", STUCK_COLOR, STUCK_COLOR, TFT_EYES_SCARED, false};
const Look DONE_LOOK{"DONE", DONE_COLOR, DONE_COLOR, TFT_EYES_HAPPY, false};
const Look FAIL_LOOK{"DIDN'T WORK", FAIL_COLOR, FAIL_COLOR, TFT_EYES_SAD, false};
const Look STUCK_LOOK{"CAN'T CONTINUE", STUCK_COLOR, STUCK_COLOR, TFT_EYES_CONFUSED, false};
const Look INTERRUPT_LOOK{"INTERRUPTED", INTERRUPT_COLOR, INTERRUPT_COLOR, TFT_EYES_SURPRISED, false};
const Look OFFLINE_LOOK{"NO WI-FI", OFFLINE_COLOR, FAIL_COLOR, TFT_EYES_SLEEPY, true};
const Look CLOUD_LOOK{"CAN'T REACH SLATE", STUCK_COLOR, STUCK_COLOR, TFT_EYES_SLEEPY, true};
const Look MUTED_LOOK{"MIC OFF", TEXT2, TEXT2, TFT_EYES_UNIMPRESSED, false};
const Look CONFIRM_LOOK{"CONFIRM?", LISTEN_COLOR, LISTEN_COLOR, TFT_EYES_ATTENTIVE, false};
const Look PAIRING_LOOK{"PAIRING", LISTEN_COLOR, LISTEN_COLOR, TFT_EYES_ATTENTIVE, false};

enum class Kind : uint8_t { FILL, RRECT, MASK, TEXT, ORB, ARC, EYES, PLOT, SHADE, BITMAP };

struct EyeDraw {
  int ex[2];
  int ey[2];
  int half[2];
  int rad[2];
  int sin[2];
  int cos[2];
  int x0[2];
  int y0[2];
  int w[2];
  int h[2];
  int open;
};

struct Item {
  Kind kind;
  uint8_t flags;
  uint16_t color;
  int16_t x;
  int16_t y;
  int16_t w;
  int16_t h;
  uint32_t key;
  uint32_t tag;
  const void* data;
  const void* source;
  uint16_t length;
  int16_t a;
  int16_t b;
  int16_t c;
  int16_t d;
  float f0;
  float f1;
  float f2;
};

struct Rect {
  int x0;
  int y0;
  int x1;
  int y1;
  bool empty() const { return x1 <= x0 || y1 <= y0; }
};

Rect intersect(const Rect& a, const Rect& b) {
  return {std::max(a.x0, b.x0), std::max(a.y0, b.y0), std::min(a.x1, b.x1),
          std::min(a.y1, b.y1)};
}

Rect bounds(const Item& item) {
  return {item.x, item.y, item.x + item.w, item.y + item.h};
}

struct Frame {
  EyeDraw eyes;
  Item items[MAX_ITEMS];
  unsigned count;
  char arena[ARENA];
  unsigned used;
  bool overflow;
  Rect card;
  bool framed;
};

struct EyeClock {
  int target = -1;
  int previous = -1;
  uint32_t changed = 0;
};

struct Renderer {
  EyeClock eyes;
  Frame frames[2];
  unsigned current;
  bool drawn;
  bool overflowing;
  DisplayExtras extras;
  unsigned extras_seen;
  bool extras_loaded;
  Rect dirty[MAX_DIRTY];
};

Renderer* renderer() {
  static Renderer* shared = [] {
#ifdef SLATE_HAS_HEAP_CAPS
    void* memory = heap_caps_calloc(1, sizeof(Renderer), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!memory) memory = std::calloc(1, sizeof(Renderer));
#else
    void* memory = std::calloc(1, sizeof(Renderer));
#endif
    return new (memory) Renderer();
  }();
  return shared;
}

uint32_t mix(uint32_t hash, const void* data, size_t size) {
  const uint8_t* bytes = static_cast<const uint8_t*>(data);
  for (size_t i = 0; i < size; ++i) hash = (hash ^ bytes[i]) * 16777619u;
  return hash;
}

template <typename T>
uint32_t mix_value(uint32_t hash, const T& value) {
  return mix(hash, &value, sizeof(value));
}

uint32_t key_of(const Item& item) {
  uint32_t hash = 2166136261u;
  hash = mix_value(hash, item.kind);
  hash = mix_value(hash, item.flags);
  hash = mix_value(hash, item.color);
  hash = mix_value(hash, item.x);
  hash = mix_value(hash, item.y);
  hash = mix_value(hash, item.w);
  hash = mix_value(hash, item.h);
  hash = mix_value(hash, item.a);
  hash = mix_value(hash, item.b);
  hash = mix_value(hash, item.c);
  hash = mix_value(hash, item.d);
  hash = mix_value(hash, item.f0);
  hash = mix_value(hash, item.f1);
  hash = mix_value(hash, item.f2);
  hash = mix_value(hash, item.length);
  hash = mix_value(hash, item.tag);
  if (item.kind == Kind::TEXT) hash = mix(hash, item.data, item.length);
  else if (item.kind == Kind::PLOT) hash = mix(hash, item.data, size_t(item.length) * 2);
  else if (item.kind == Kind::EYES) hash = mix(hash, item.data, sizeof(EyeDraw));
  else hash = mix_value(hash, item.data);
  hash = mix_value(hash, item.source);
  return hash;
}

const TftGlyph* glyph_of(const TftFont& font, char ch) {
  uint8_t code = uint8_t(ch);
  if (code < TFT_FIRST_CHAR || code >= TFT_FIRST_CHAR + TFT_CHAR_COUNT) return nullptr;
  const TftGlyph* glyph = &font.glyphs[code - TFT_FIRST_CHAR];
  if (!glyph->advance16 && !glyph->width) return nullptr;
  return glyph;
}

int width16(const TftFont& font, const char* text, unsigned length) {
  int total = 0;
  for (unsigned i = 0; i < length; ++i) {
    const TftGlyph* glyph = glyph_of(font, text[i]);
    if (glyph) total += glyph->advance16;
  }
  return total;
}

int text_width(const TftFont& font, const char* text, unsigned length) {
  return width16(font, text, length) / 16;
}

int text_width(const TftFont& font, const char* text) {
  return text_width(font, text, unsigned(std::strlen(text)));
}

int floor_div(int value, int divisor) {
  return value >= 0 ? value / divisor : -((-value + divisor - 1) / divisor);
}

uint16_t blend(uint16_t pixel, uint16_t color, int alpha, int levels) {
  if (alpha <= 0) return pixel;
  if (alpha >= levels) return color;
  int half = levels / 2;
  int r = pixel >> 11, g = (pixel >> 5) & 63, b = pixel & 31;
  int cr = color >> 11, cg = (color >> 5) & 63, cb = color & 31;
  r += floor_div((cr - r) * alpha + half, levels);
  g += floor_div((cg - g) * alpha + half, levels);
  b += floor_div((cb - b) * alpha + half, levels);
  return uint16_t((r << 11) | (g << 5) | b);
}

uint16_t scale_color(uint16_t color, int percent) {
  int r = ((color >> 11) * percent + 50) / 100;
  int g = (((color >> 5) & 63) * percent + 50) / 100;
  int b = ((color & 31) * percent + 50) / 100;
  return uint16_t((r << 11) | (g << 5) | b);
}

uint16_t from24(uint32_t color) {
  return uint16_t(((color >> 19) << 11) | (((color >> 10) & 63) << 5) | ((color >> 3) & 31));
}

int mask_value(const uint8_t* bits, unsigned index, uint8_t bpp) {
  if (bpp == 4) {
    uint8_t byte = bits[index >> 1];
    return (index & 1) ? (byte & 15) : (byte >> 4);
  }
  return (bits[index >> 3] >> (7 - (index & 7))) & 1;
}

void draw_mask(uint16_t* pixels, int x, int y, int w, int h, const uint8_t* bits, uint8_t bpp,
               uint16_t color, const Rect& clip) {
  const int levels = (1 << bpp) - 1;
  Rect area = intersect(clip, {x, y, x + w, y + h});
  for (int py = area.y0; py < area.y1; ++py) {
    for (int px = area.x0; px < area.x1; ++px) {
      int alpha = mask_value(bits, unsigned((py - y) * w + (px - x)), bpp);
      if (alpha) pixels[py * W + px] = blend(pixels[py * W + px], color, alpha, levels);
    }
  }
}

int rrect_coverage(int i, int j, int w, int h, int r16) {
  const int w16 = w * 16, h16 = h * 16;
  if ((i * 16 + 1 >= r16 && i * 16 + 15 <= w16 - r16) ||
      (j * 16 + 1 >= r16 && j * 16 + 15 <= h16 - r16)) {
    return 15;
  }
  int count = 0;
  const int64_t limit = int64_t(r16) * r16;
  for (int b = 0; b < 8; ++b) {
    int sy = j * 16 + 2 * b + 1;
    int cy = sy < r16 ? r16 : (sy > h16 - r16 ? h16 - r16 : sy);
    int64_t dy = sy - cy;
    for (int a = 0; a < 8; ++a) {
      int sx = i * 16 + 2 * a + 1;
      int cx = sx < r16 ? r16 : (sx > w16 - r16 ? w16 - r16 : sx);
      int64_t dx = sx - cx;
      if (dx * dx + dy * dy <= limit) ++count;
    }
  }
  return (count * 15 + 32) / 64;
}

void draw_rrect(uint16_t* pixels, const Item& item, const Rect& clip) {
  const int r16 = std::min<int>(item.a, 8 * std::min<int>(item.w, item.h));
  Rect area = intersect(clip, bounds(item));
  for (int py = area.y0; py < area.y1; ++py) {
    for (int px = area.x0; px < area.x1; ++px) {
      int alpha = rrect_coverage(px - item.x, py - item.y, item.w, item.h, r16);
      if (alpha) pixels[py * W + px] = blend(pixels[py * W + px], item.color, alpha, 15);
    }
  }
}

void draw_text(uint16_t* pixels, const Item& item, const Rect& clip) {
  const TftFont& font = *static_cast<const TftFont*>(item.source);
  const char* text = static_cast<const char*>(item.data);
  int pen16 = item.a * 16;
  const int base = item.b + font.ascent;
  for (unsigned i = 0; i < item.length; ++i) {
    const TftGlyph* glyph = glyph_of(font, text[i]);
    if (!glyph) continue;
    if (glyph->width) {
      draw_mask(pixels, floor_div(pen16, 16) + glyph->x, base + glyph->y, glyph->width,
                glyph->height, font.bits + glyph->offset, font.bpp, item.color, clip);
    }
    pen16 += glyph->advance16;
  }
}

struct OrbMath {
  float scale;
  float core;
  float halo;
  int half;
};

OrbMath orb_math(float radius, float scale, int cap) {
  if ((radius + 12.0f) * scale > float(cap - 2)) scale = float(cap - 2) / (radius + 12.0f);
  OrbMath math;
  math.scale = scale;
  math.core = radius * scale;
  math.halo = (radius + 12.0f) * scale;
  math.half = std::min(cap, int(std::ceil(math.halo)) + 1);
  return math;
}

uint16_t orb_pixel(float dx, float dy, const OrbMath& math, float core_scale, float halo_scale,
                   bool hollow, float dim, unsigned r, unsigned g, unsigned b) {
  float squared = dx * dx + dy * dy;
  float core = std::max(0.0f, 1.0f - squared * core_scale);
  float halo = std::max(0.0f, 1.0f - squared * halo_scale);
  float intensity;
  if (hollow) {
    float distance = std::sqrt(squared);
    float ring = std::min(1.0f, std::max(0.0f, 1.6f - std::fabs(distance - math.core + 2.0f) / 1.4f));
    intensity = std::min(1.0f, ring + 0.1f * halo * halo);
  } else {
    float edge = std::min(1.0f, core * 4.0f);
    intensity = std::min(1.0f, edge * edge * (3.0f - 2.0f * edge) * (0.55f + 0.45f * core) +
                                   0.18f * halo * halo);
  }
  intensity = intensity * dim;
  unsigned pr = unsigned(float(r) * intensity + 0.5f);
  unsigned pg = unsigned(float(g) * intensity + 0.5f);
  unsigned pb = unsigned(float(b) * intensity + 0.5f);
  return uint16_t((pr << 11) | (pg << 5) | pb);
}

void draw_orb(uint16_t* pixels, const Item& item, const Rect& clip) {
  const int cx = item.a, cy = item.b, cap = item.c;
  const bool hollow = item.flags & 1;
  OrbMath math = orb_math(item.f0, item.f1, cap);
  const float middle_x = 0.5f * float(2 * cx + 1);
  const float middle_y = 0.5f * float(2 * cy + 1);
  const float core_scale = 1.0f / (math.core * math.core);
  const float halo_scale = 1.0f / (math.halo * math.halo);
  const unsigned r = item.color >> 11, g = (item.color >> 5) & 63, b = item.color & 31;
  const Rect box = bounds(item);
  const Rect area = intersect(clip, box);
  if (area.x0 == box.x0 && area.y0 == box.y0 && area.x1 == box.x1 && area.y1 == box.y1) {
    const int mirror_x = 2 * cx + 1, mirror_y = 2 * cy + 1;
    for (int y = box.y0; y <= cy; ++y) {
      float dy = float(y) - middle_y;
      for (int x = box.x0; x <= cx; ++x) {
        uint16_t pixel = orb_pixel(float(x) - middle_x, dy, math, core_scale, halo_scale, hollow,
                                   item.f2, r, g, b);
        pixels[y * W + x] = pixel;
        pixels[y * W + mirror_x - x] = pixel;
        pixels[(mirror_y - y) * W + x] = pixel;
        pixels[(mirror_y - y) * W + mirror_x - x] = pixel;
      }
    }
    return;
  }
  for (int y = area.y0; y < area.y1; ++y) {
    float dy = float(y) - middle_y;
    for (int x = area.x0; x < area.x1; ++x) {
      pixels[y * W + x] = orb_pixel(float(x) - middle_x, dy, math, core_scale, halo_scale, hollow,
                                    item.f2, r, g, b);
    }
  }
}

int atan16(int dy, int dx) {
  int ax = dx < 0 ? -dx : dx, ay = dy < 0 ? -dy : dy;
  int big = std::max(ax, ay), small = std::min(ax, ay);
  if (!big) return 0;
  int angle = TFT_ATAN16[(small * 256 + big / 2) / big];
  if (ay > ax) angle = 1440 - angle;
  if (dx < 0) angle = 2880 - angle;
  if (dy < 0) angle = 5760 - angle;
  return angle % 5760;
}

constexpr int AREA_LEVELS = 64;

struct PlotMath {
  int n;
  int xs[CHART_POINTS];
  int ys[CHART_POINTS];
};

void plot_math(PlotMath& m, const uint16_t* points, int n, int pw, int ph) {
  m.n = n;
  for (int i = 0; i < n; ++i) {
    m.xs[i] = 8 + (i * (pw - 1) * 16) / (n - 1);
    m.ys[i] = 8 + ((1000 - int(points[i])) * (ph - 1) * 16) / 1000;
  }
}

int plot_at(const PlotMath& m, int x) {
  x = std::min(std::max(x, m.xs[0]), m.xs[m.n - 1]);
  int j = 0;
  while (j < m.n - 2 && m.xs[j + 1] <= x) ++j;
  if (m.xs[j + 1] == m.xs[j]) return m.ys[j];
  return m.ys[j] + floor_div((m.ys[j + 1] - m.ys[j]) * (x - m.xs[j]), m.xs[j + 1] - m.xs[j]);
}

int plot_row(int value, int ph) { return (8 + ((1000 - value) * (ph - 1) * 16) / 1000) / 16; }

void draw_plot(uint16_t* pixels, const Item& item, const Rect& clip) {
  const uint16_t* points = static_cast<const uint16_t*>(item.data);
  const int n = item.length, pw = item.w, ph = item.h, half = item.a;
  if (n < 2 || pw < 1 || ph < 1) return;
  const bool area_on = item.flags & 1;
  const int base_row = item.b >= 0 ? plot_row(item.b, ph) : -1;
  PlotMath m;
  plot_math(m, points, n, pw, ph);
  Rect area = intersect(clip, bounds(item));
  const int span = std::max(ph - 1, 1);
  for (int px = area.x0; px < area.x1; ++px) {
    const int c = px - item.x;
    const int left = c * 16, right = left + 16;
    int lo = std::min(plot_at(m, left), plot_at(m, right));
    int hi = std::max(plot_at(m, left), plot_at(m, right));
    for (int k = 0; k < n; ++k) {
      if (m.xs[k] >= left && m.xs[k] <= right) {
        lo = std::min(lo, m.ys[k]);
        hi = std::max(hi, m.ys[k]);
      }
    }
    const int center = (lo + hi) / 2;
    const bool dash = (c / 4) % 2 == 0;
    for (int py = area.y0; py < area.y1; ++py) {
      const int r = py - item.y, r16 = r * 16;
      uint16_t& pixel = pixels[py * W + px];
      if (r == base_row && dash) pixel = blend(pixel, TEXT3, 15, 15);
      if (area_on) {
        const int below = std::min(std::max(r16 + 16 - center, 0), 16);
        const int grad = (item.c * (ph - 1 - r) + item.d * r) / span;
        pixel = blend(pixel, item.color, grad * below / 16, AREA_LEVELS);
      }
      const int cover = std::min(std::max(std::min(r16 + 16, hi + half) - std::max(r16, lo - half), 0), 16);
      const int alpha = (cover * 15 + 8) / 16;
      pixel = blend(pixel, item.color, alpha, 15);
    }
  }
}

void draw_shade(uint16_t* pixels, const Item& item, const Rect& clip) {
  const int span = std::max(item.h - 1, 1);
  Rect area = intersect(clip, bounds(item));
  for (int py = area.y0; py < area.y1; ++py) {
    const int r = py - item.y;
    const int alpha = (item.a * (item.h - 1 - r) + item.b * r) / span;
    for (int px = area.x0; px < area.x1; ++px) {
      pixels[py * W + px] = blend(pixels[py * W + px], item.color, alpha, AREA_LEVELS);
    }
  }
}

void draw_bitmap(uint16_t* pixels, const Item& item, const Rect& clip) {
  const uint8_t* indices = static_cast<const uint8_t*>(item.data);
  const uint16_t* palette = static_cast<const uint16_t*>(item.source);
  const int ix = item.a, iy = item.b, scale = item.c, clear = item.d;
  const int iw = item.length, ih = int(item.f0);
  const int dw = iw * scale, dh = ih * scale;
  const int r16 = std::min(160, 8 * std::min(dw, dh));
  const bool round = item.flags & 1;
  Rect area = intersect(clip, bounds(item));
  for (int py = area.y0; py < area.y1; ++py) {
    const int sy = (py - iy) / scale;
    for (int px = area.x0; px < area.x1; ++px) {
      const int index = indices[sy * iw + (px - ix) / scale];
      if (index == clear) continue;
      const int alpha = round ? rrect_coverage(px - ix, py - iy, dw, dh, r16) : 15;
      if (alpha) pixels[py * W + px] = blend(pixels[py * W + px], palette[index], alpha, 15);
    }
  }
}

int arc_half(float radius, float thickness) { return int(std::ceil(radius + thickness)) + 2; }

void draw_arc(uint16_t* pixels, const Item& item, const Rect& clip) {
  const int cx = item.a, cy = item.b, start = item.c, sweep = item.d;
  const bool tail = item.flags & 1;
  const int dashes = item.flags >> 1;
  const float radius = item.f0, thickness = item.f1;
  Rect area = intersect(clip, bounds(item));
  for (int y = area.y0; y < area.y1; ++y) {
    int dy = y - cy;
    for (int x = area.x0; x < area.x1; ++x) {
      int dx = x - cx;
      float distance = std::sqrt(float(dx * dx + dy * dy));
      float radial =
          std::min(1.0f, std::max(0.0f, thickness * 0.5f + 0.5f - std::fabs(distance - radius)));
      if (radial <= 0.0f) continue;
      int relative = ((atan16(dy, dx) - start) % 5760 + 5760) % 5760;
      if (relative > sweep) continue;
      if (dashes) {
        int segment = 5760 / dashes;
        if ((relative % segment) * 100 >= segment * 62) continue;
      }
      float along = tail ? float(relative) / float(std::max(sweep, 1)) : 1.0f;
      float alpha = radial * along;
      int a4 = int(alpha * 15.0f + 0.5f);
      if (a4) pixels[y * W + x] = blend(pixels[y * W + x], item.color, a4, 15);
    }
  }
}

struct EyeShape {
  int x;
  int y;
  int half;
  int rad;
  int tilt;
};

struct FaceState {
  EyeShape eye[2];
  int open;
};

int mix_int(int a, int b, int k) { return a + floor_div((b - a) * k, 256); }

EyeShape eye_of(const TftEye& e) { return {e.x, e.y, e.half, e.rad, e.tilt}; }

FaceState animate_face(int index, uint32_t frame, unsigned level) {
  const TftExpression& e = TFT_EXPRESSIONS[index];
  FaceState f{{eye_of(e.left), eye_of(e.right)}, 256};
  int dx = 0, dy = 0;
  if (e.drift_x || e.drift_y) {
    dx = floor_div(TFT_EYES_SINE[(frame / 2) % 120] * e.drift_x, 256);
    dy = floor_div(TFT_EYES_SINE[(frame / 2 + 30) % 120] * e.drift_y, 256);
  }
  if (index == TFT_EYES_EXCITED) dy -= int(level * 34 / 1000);
  if (index == TFT_EYES_ATTENTIVE) {
    const int grow = int(level * 10 / 1000);
    f.eye[0].half += grow;
    f.eye[1].half += grow;
  }
  for (EyeShape& eye : f.eye) {
    eye.x += dx;
    eye.y += dy;
  }
  const uint32_t cycle = frame % TFT_EYES_CYCLE_VALUE;
  if (e.blink && cycle >= uint32_t(TFT_EYES_BLINK_AT_VALUE) &&
      cycle < uint32_t(TFT_EYES_BLINK_AT_VALUE) + TFT_EYES_BLINK_FRAMES) {
    f.open = TFT_EYES_BLINK[cycle - TFT_EYES_BLINK_AT_VALUE];
  }
  return f;
}

FaceState tween_face(const FaceState& a, const FaceState& b, int k) {
  FaceState out{};
  for (int i = 0; i < 2; ++i) {
    out.eye[i] = {mix_int(a.eye[i].x, b.eye[i].x, k), mix_int(a.eye[i].y, b.eye[i].y, k),
                  mix_int(a.eye[i].half, b.eye[i].half, k), mix_int(a.eye[i].rad, b.eye[i].rad, k),
                  mix_int(a.eye[i].tilt, b.eye[i].tilt, k)};
  }
  out.open = mix_int(a.open, b.open, k);
  return out;
}

int face_name(int look_eyes, bool sleeps, uint32_t since, int override) {
  if (override >= 0) return override;
  if (sleeps && since >= uint32_t(TFT_EYES_SLEEP_AFTER_VALUE)) return TFT_EYES_ASLEEP;
  return look_eyes;
}

FaceState face_state(int look_eyes, bool sleeps, int previous, uint32_t since, uint32_t frame,
                     unsigned level, int override) {
  const int name = face_name(look_eyes, sleeps, since, override);
  const FaceState target = animate_face(name, frame, level);
  const uint32_t sleep = TFT_EYES_SLEEP_AFTER_VALUE;
  if (override < 0 && sleeps && since >= sleep && since < sleep + TFT_EYES_TWEEN_VALUE) {
    return tween_face(animate_face(TFT_EYES_SLEEPY, frame, level), target,
                      TFT_EYES_EASE[since - sleep]);
  }
  if (since >= uint32_t(TFT_EYES_TWEEN_VALUE) || previous < 0) return target;
  return tween_face(animate_face(previous, frame, level), target, TFT_EYES_EASE[since]);
}

EyeDraw eye_geometry(const FaceState& face, int cx, int cy, int r16, int size16) {
  EyeDraw d{};
  d.open = std::max(face.open, TFT_EYES_CLOSED_VALUE);
  for (int i = 0; i < 2; ++i) {
    const EyeShape& eye = face.eye[i];
    const int inward = i == 0 ? TFT_EYES_CLOSER_VALUE : -TFT_EYES_CLOSER_VALUE;
    d.ex[i] = cx * 16 + 8 + floor_div(eye.x * r16, 256) + inward;
    d.ey[i] = cy * 16 + 8 + floor_div(eye.y * r16, 256);
    d.half[i] = eye.half * size16 / 256;
    d.rad[i] = eye.rad * size16 / 256;
    const int angle = ((eye.tilt % 360) + 360) % 360;
    d.sin[i] = TFT_EYES_SIN[angle];
    d.cos[i] = TFT_EYES_SIN[(angle + 90) % 360];
    const int reach_x = (std::abs(d.half[i] * d.sin[i]) / 1024 + d.rad[i]) / 16 + 2;
    const int reach_y = (std::abs(d.half[i] * d.cos[i]) / 1024 + d.rad[i]) / 16 + 2;
    d.x0[i] = floor_div(d.ex[i], 16) - reach_x;
    d.y0[i] = floor_div(d.ey[i], 16) - reach_y;
    d.w[i] = 2 * reach_x + 1;
    d.h[i] = 2 * reach_y + 1;
  }
  return d;
}

void draw_eyes(uint16_t* pixels, const Item& item, const Rect& clip) {
  const EyeDraw& d = *static_cast<const EyeDraw*>(item.data);
  const int step = 16 / TFT_EYES_SAMPLES_VALUE;
  for (int i = 0; i < 2; ++i) {
    const Rect area = intersect(clip, {d.x0[i], d.y0[i], d.x0[i] + d.w[i], d.y0[i] + d.h[i]});
    const int32_t limit = d.half[i] * d.open * 1024;
    const int32_t reach = d.rad[i] * d.open * 1024;
    const int64_t reach2 = int64_t(reach) * reach;
    const int32_t c = d.cos[i], sn = d.sin[i];
    for (int py = area.y0; py < area.y1; ++py) {
      for (int px = area.x0; px < area.x1; ++px) {
        int count = 0;
        for (int sy = 0; sy < TFT_EYES_SAMPLES_VALUE; ++sy) {
          const int32_t wy = (py * 16 + sy * step + step / 2 - d.ey[i]) * 256;
          for (int sx = 0; sx < TFT_EYES_SAMPLES_VALUE; ++sx) {
            const int32_t wx = (px * 16 + sx * step + step / 2 - d.ex[i]) * d.open;
            const int32_t u = wx * c + wy * sn;
            if (u > reach || u < -reach) continue;
            const int32_t v = wx * sn - wy * c;
            const int32_t near = v > limit ? v - limit : v < -limit ? v + limit : 0;
            if (near > reach || near < -reach) continue;
            if (int64_t(u) * u + int64_t(near) * near <= reach2) ++count;
          }
        }
        const int samples = TFT_EYES_SAMPLES_VALUE * TFT_EYES_SAMPLES_VALUE;
        const int alpha = (count * 15 + samples / 2) / samples;
        if (alpha) pixels[py * W + px] = blend(pixels[py * W + px], item.color, alpha, 15);
      }
    }
  }
}


constexpr int NONE = -1;

struct Builder {
  Frame& f;

  void push(Item item) {
    if (f.count == MAX_ITEMS) {
      f.overflow = true;
      return;
    }
    item.key = key_of(item);
    const Rect box = bounds(item);
    for (unsigned i = 0; i < f.count; ++i) {
      if (!intersect(box, bounds(f.items[i])).empty()) item.key = mix_value(item.key, f.items[i].key);
    }
    f.items[f.count++] = item;
  }

  const char* keep(const char* text, unsigned length) {
    if (f.used + length + 1 > ARENA) {
      f.overflow = true;
      return "";
    }
    char* target = f.arena + f.used;
    std::memcpy(target, text, length);
    target[length] = 0;
    f.used += length + 1;
    return target;
  }

  void fill(int x, int y, int w, int h, uint16_t color) {
    Rect area = intersect({x, y, x + w, y + h}, {0, 0, W, H});
    if (area.empty()) return;
    Item item{};
    item.kind = Kind::FILL;
    item.color = color;
    item.x = int16_t(area.x0);
    item.y = int16_t(area.y0);
    item.w = int16_t(area.x1 - area.x0);
    item.h = int16_t(area.y1 - area.y0);
    push(item);
  }

  void rrect(int x, int y, int w, int h, int r16, uint16_t color) {
    if (w <= 0 || h <= 0) return;
    Item item{};
    item.kind = Kind::RRECT;
    item.color = color;
    item.x = int16_t(x);
    item.y = int16_t(y);
    item.w = int16_t(w);
    item.h = int16_t(h);
    item.a = int16_t(r16);
    push(item);
  }

  void mask(int x, int y, const TftMask& mask, uint16_t color) {
    Item item{};
    item.kind = Kind::MASK;
    item.color = color;
    item.x = int16_t(x);
    item.y = int16_t(y);
    item.w = mask.width;
    item.h = mask.height;
    item.data = mask.bits;
    push(item);
  }

  int icon(int x, int y, const TftIcon& icon, const int* colors) {
    for (unsigned i = 0; i < icon.count; ++i) {
      const TftLayer& layer = icon.layers[i];
      if (colors[layer.role] != NONE) mask(x, y, layer.mask, uint16_t(colors[layer.role]));
    }
    return icon.width;
  }

  int text(const TftFont& font, int x, int top, const char* text, unsigned length,
           uint16_t color) {
    const char* kept = keep(text, length);
    int pen16 = x * 16;
    const int base = top + font.ascent;
    Rect ink{1 << 20, 1 << 20, -1, -1};
    for (unsigned i = 0; i < length; ++i) {
      const TftGlyph* glyph = glyph_of(font, kept[i]);
      if (!glyph) continue;
      if (glyph->width) {
        int gx = floor_div(pen16, 16) + glyph->x, gy = base + glyph->y;
        ink = {std::min(ink.x0, gx), std::min(ink.y0, gy), std::max(ink.x1, gx + glyph->width),
               std::max(ink.y1, gy + glyph->height)};
      }
      pen16 += glyph->advance16;
    }
    if (ink.x1 >= 0) {
      Item item{};
      item.kind = Kind::TEXT;
      item.color = color;
      item.x = int16_t(ink.x0);
      item.y = int16_t(ink.y0);
      item.w = int16_t(ink.x1 - ink.x0);
      item.h = int16_t(ink.y1 - ink.y0);
      item.a = int16_t(x);
      item.b = int16_t(top);
      item.data = kept;
      item.source = &font;
      item.length = uint16_t(length);
      push(item);
    }
    return floor_div(pen16, 16);
  }

  int text(const TftFont& font, int x, int top, const char* value, uint16_t color) {
    return text(font, x, top, value, unsigned(std::strlen(value)), color);
  }

  void center(const TftFont& font, int cx, int top, const char* value, uint16_t color) {
    text(font, cx - floor_div(text_width(font, value), 2), top, value, color);
  }

  void right(const TftFont& font, int edge, int top, const char* value, uint16_t color) {
    text(font, edge - text_width(font, value), top, value, color);
  }

  const char* fit(const TftFont& font, const char* value, int width) {
    unsigned length = unsigned(std::strlen(value));
    if (text_width(font, value, length) <= width) return keep(value, length);
    const int dots = width16(font, "...", 3);
    while (length && (width16(font, value, length) + dots) / 16 > width) --length;
    while (length && value[length - 1] == ' ') --length;
    char line[128];
    length = std::min<unsigned>(length, sizeof(line) - 4);
    std::memcpy(line, value, length);
    std::memcpy(line + length, "...", 3);
    return keep(line, length + 3);
  }

  const char* fit_tail(const TftFont& font, const char* value, int width) {
    unsigned length = unsigned(std::strlen(value));
    if (text_width(font, value, length) <= width) return keep(value, length);
    const int dots = width16(font, "...", 3);
    unsigned start = 0;
    while (start < length && (width16(font, value + start, length - start) + dots) / 16 > width) {
      ++start;
    }
    while (start < length && value[start] == ' ') ++start;
    char line[128];
    unsigned rest = std::min<unsigned>(length - start, sizeof(line) - 4);
    std::memcpy(line, "...", 3);
    std::memcpy(line + 3, value + start, rest);
    return keep(line, rest + 3);
  }

  unsigned wrap(const TftFont& font, const char* value, int width, unsigned max_lines,
                const char** lines, unsigned* lengths, unsigned capacity) {
    char current[192];
    unsigned size = 0;
    unsigned count = 0;
    auto append = [&](const char* line, unsigned length) {
      if (count < capacity) {
        lines[count] = keep(line, length);
        lengths[count] = length;
      }
      ++count;
    };
    const unsigned total = unsigned(std::strlen(value));
    unsigned start = 0;
    for (unsigned i = 0; i <= total; ++i) {
      if (i < total && value[i] != ' ') continue;
      const char* word = value + start;
      unsigned word_length = i - start;
      start = i + 1;
      char trial[192];
      unsigned trial_length = 0;
      if (size) {
        std::memcpy(trial, current, size);
        trial[size] = ' ';
        trial_length = size + 1;
      }
      std::memcpy(trial + trial_length, word, word_length);
      trial_length += word_length;
      if (text_width(font, trial, trial_length) <= width) {
        std::memcpy(current, trial, trial_length);
        size = trial_length;
        continue;
      }
      if (size) append(current, size);
      std::memcpy(current, word, word_length);
      size = word_length;
      while (text_width(font, current, size) > width) {
        unsigned cut = size;
        while (cut > 1 && text_width(font, current, cut) > width) --cut;
        append(current, cut);
        std::memmove(current, current + cut, size - cut);
        size -= cut;
      }
    }
    if (size) append(current, size);
    if (max_lines && count > max_lines) {
      count = max_lines;
      unsigned length = lengths[count - 1];
      const char* last = lines[count - 1];
      const int dots = width16(font, "...", 3);
      while (length && (width16(font, last, length) + dots) / 16 > width) --length;
      while (length && last[length - 1] == ' ') --length;
      char line[192];
      std::memcpy(line, last, length);
      std::memcpy(line + length, "...", 3);
      lines[count - 1] = keep(line, length + 3);
      lengths[count - 1] = length + 3;
    }
    return std::min(count, capacity);
  }

  int paragraph(const TftFont& font, int x, int y, const char* value, int width, uint16_t color,
                unsigned max_lines, int gap = 3) {
    const char* lines[16];
    unsigned lengths[16];
    unsigned count = wrap(font, value, width, max_lines, lines, lengths, 16);
    const int step = font.size + gap + 2;
    for (unsigned i = 0; i < count; ++i) text(font, x, y + int(i) * step, lines[i], lengths[i], color);
    return y + int(count) * step;
  }

  OrbMath orb(const OrbLayout& layout, uint16_t color, float radius, bool hollow, float dim) {
    OrbMath math = orb_math(radius, layout.scale, layout.cap);
    Item item{};
    item.kind = Kind::ORB;
    item.flags = hollow ? 1 : 0;
    item.color = color;
    item.x = int16_t(layout.cx + 1 - math.half);
    item.y = int16_t(layout.cy + 1 - math.half);
    item.w = int16_t(2 * math.half);
    item.h = int16_t(2 * math.half);
    item.a = int16_t(layout.cx);
    item.b = int16_t(layout.cy);
    item.c = int16_t(layout.cap);
    item.f0 = radius;
    item.f1 = layout.scale;
    item.f2 = dim;
    push(item);
    return math;
  }

  void plot(int x, int y, int pw, int ph, const uint16_t* points, unsigned n, uint16_t color,
            int half16, bool area, int base) {
    if (n < 2 || pw < 1 || ph < 1) return;
    Item item{};
    item.kind = Kind::PLOT;
    item.flags = area ? 1 : 0;
    item.color = color;
    item.x = int16_t(x);
    item.y = int16_t(y);
    item.w = int16_t(pw);
    item.h = int16_t(ph);
    item.a = int16_t(half16);
    item.b = int16_t(base);
    item.c = 26;
    item.d = 2;
    item.data = points;
    item.length = uint16_t(n);
    push(item);
  }

  void shade(int x, int y, int w, int h, int a0, int a1, uint16_t color) {
    if (w <= 0 || h <= 0) return;
    Item item{};
    item.kind = Kind::SHADE;
    item.color = color;
    item.x = int16_t(x);
    item.y = int16_t(y);
    item.w = int16_t(w);
    item.h = int16_t(h);
    item.a = int16_t(a0);
    item.b = int16_t(a1);
    push(item);
  }

  void bitmap(int x, int y, const BitmapView& view, unsigned frame, int scale, int clear, bool round,
              const Rect& clip, uint32_t generation) {
    const int dw = view.w * scale, dh = view.h * scale;
    Rect box = intersect(intersect({x, y, x + dw, y + dh}, clip), {0, 0, W, H});
    if (box.empty()) return;
    Item item{};
    item.kind = Kind::BITMAP;
    item.flags = round ? 1 : 0;
    item.x = int16_t(box.x0);
    item.y = int16_t(box.y0);
    item.w = int16_t(box.x1 - box.x0);
    item.h = int16_t(box.y1 - box.y0);
    item.a = int16_t(x);
    item.b = int16_t(y);
    item.c = int16_t(scale);
    item.d = int16_t(clear);
    item.f0 = float(view.h);
    item.length = view.w;
    item.data = view.indices + size_t(frame) * view.w * view.h;
    item.source = view.palette;
    item.tag = generation * 16 + frame;
    push(item);
  }

  void eyes(const EyeDraw& draw, uint16_t color) {
    f.eyes = draw;
    Item item{};
    item.kind = Kind::EYES;
    item.color = color;
    Rect box{draw.x0[0], draw.y0[0], draw.x0[0] + draw.w[0], draw.y0[0] + draw.h[0]};
    box = {std::min(box.x0, draw.x0[1]), std::min(box.y0, draw.y0[1]),
           std::max(box.x1, draw.x0[1] + draw.w[1]), std::max(box.y1, draw.y0[1] + draw.h[1])};
    item.x = int16_t(box.x0);
    item.y = int16_t(box.y0);
    item.w = int16_t(box.x1 - box.x0);
    item.h = int16_t(box.y1 - box.y0);
    item.data = &f.eyes;
    push(item);
  }

  void arc(int cx, int cy, float radius, float thickness, int start, int sweep, uint16_t color,
           bool tail, int dashes) {
    const int half = arc_half(radius, thickness);
    Item item{};
    item.kind = Kind::ARC;
    item.flags = uint8_t((tail ? 1 : 0) | (dashes << 1));
    item.color = color;
    item.x = int16_t(cx - half);
    item.y = int16_t(cy - half);
    item.w = int16_t(2 * half + 1);
    item.h = int16_t(2 * half + 1);
    item.a = int16_t(cx);
    item.b = int16_t(cy);
    item.c = int16_t(((start % 5760) + 5760) % 5760);
    item.d = int16_t(sweep);
    item.f0 = radius;
    item.f1 = thickness;
    push(item);
  }
};

int line_step(const TftFont& font, int gap) { return font.size + gap + 2; }

enum class Content : uint8_t { NONE, NOTE, OUTCOME, CARD };

struct Scene {
  SlateState state;
  DisplayConfig config;
  DisplayDevice device;
  const DisplayExtras* extras;
  uint32_t frame;
  unsigned level;
  bool clock;
  char time[12];
  char clock_text[8];
  char meridiem[3];
  char date[32];
  Content content;
  bool timer;
  uint32_t timer_remaining;
  uint32_t confirm_remaining;
  bool glance;
  int32_t pairing;
  uint8_t tasks;
  EyeClock* eyes;
  int eye_pin_since;
  int eye_pin_from;
  int expression;
  DisplayHint hint;
  uint32_t follow_remaining;
  uint32_t follow_total;
};

struct RingSpec {
  enum Type : uint8_t { NONE, THINKING, JOINING, PROGRESS, FOLLOW } type;
  uint32_t remaining;
  uint32_t total;
};

void clock_text(char* out, size_t size, uint32_t seconds) {
  if (seconds >= 3600) {
    std::snprintf(out, size, "%lu:%02lu:%02lu", static_cast<unsigned long>(seconds / 3600),
                  static_cast<unsigned long>(seconds / 60 % 60),
                  static_cast<unsigned long>(seconds % 60));
  } else {
    std::snprintf(out, size, "%lu:%02lu", static_cast<unsigned long>(seconds / 60),
                  static_cast<unsigned long>(seconds % 60));
  }
}

void upper(char* out, size_t size, const char* text) {
  size_t i = 0;
  for (; text[i] && i + 1 < size; ++i) {
    char ch = text[i];
    out[i] = ch >= 'a' && ch <= 'z' ? char(ch - 32) : ch;
  }
  out[i] = 0;
}

void degrees(char* out, size_t size, int value) {
  std::snprintf(out, size, "%d%c", value, TFT_DEGREE);
}

struct Screen {
  Builder& b;
  const Scene& s;

  void status_bar(bool show_time) {
    const TftFont& status = TFT_FONT_STATUS;
    const bool has_pill = s.timer || s.tasks;
    const bool time_shown = show_time && s.clock && !has_pill;
    if (time_shown) b.text(status, MARGIN + 2, 5, s.time, TEXT2);
    int x = W - MARGIN;
    if (s.device.battery_percent >= 0) {
      const int percent = s.device.battery_percent;
      x -= TFT_ICON_BATTERY.width;
      const bool low = percent <= 15 && !s.device.charging;
      int shell[10] = {TEXT2, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
      b.icon(x, 7, TFT_ICON_BATTERY, shell);
      int level = (17 * percent + 50) / 100;
      if (level) b.rrect(x + 2, 9, level, 7, 19, low ? FAIL_COLOR : TEXT2);
      if (s.device.charging) {
        int bolt[10] = {NONE, NONE, NONE, NONE, NONE, NONE, NONE, SPEAK_COLOR, NONE, NONE};
        b.icon(x, 7, TFT_ICON_BATTERY, bolt);
      }
      char label[8];
      std::snprintf(label, sizeof(label), "%d%%", percent);
      x -= 4 + text_width(status, label);
      b.text(status, x, 5, label, TEXT2);
      x -= 12;
    }
    x -= TFT_ICON_WIFI_16.width;
    if (s.config.link == LinkStatus::NO_WIFI) {
      int colors[10] = {TEXT3, TEXT3, TEXT3, NONE, NONE, NONE, NONE, NONE, NONE, FAIL_COLOR};
      b.icon(x, 6, TFT_ICON_WIFI_16, colors);
    } else {
      int bars = s.device.wifi_bars;
      int colors[10] = {TEXT2, bars >= 2 ? TEXT2 : TEXT3, bars >= 3 ? TEXT2 : TEXT3, NONE, NONE,
                        NONE, NONE, NONE, NONE, NONE};
      b.icon(x, 6, TFT_ICON_WIFI_16, colors);
    }
    x -= 12;
    x -= TFT_ICON_MIC.width;
    if (s.state == SLATE_MUTE) {
      int colors[10] = {NONE, TEXT2, NONE, NONE, NONE, NONE, NONE, NONE, NONE, FAIL_COLOR};
      b.icon(x, 5, TFT_ICON_MIC, colors);
    } else {
      int colors[10] = {TEXT2, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
      b.icon(x, 5, TFT_ICON_MIC, colors);
    }
    char pill[32] = "";
    uint16_t dot = 0;
    if (s.timer) {
      char remaining[12];
      clock_text(remaining, sizeof(remaining), s.timer_remaining);
      std::snprintf(pill, sizeof(pill), "Timer %s", remaining);
      dot = SPEAK_COLOR;
    } else if (s.tasks) {
      std::snprintf(pill, sizeof(pill), "%u task%s running", unsigned(s.tasks),
                    s.tasks > 1 ? "s" : "");
      dot = THINK_COLOR;
    }
    if (pill[0]) {
      const TftFont& small = TFT_FONT_SMALL;
      int w = text_width(small, pill) + 22;
      const int px = MARGIN + 2;
      b.rrect(px, 4, w, 17, 136, SURFACE_LINE);
      b.rrect(px + 8, 10, 5, 5, 40, dot);
      b.text(small, px + 17, 5, pill, TEXT);
    }
  }

  float breathing_radius(uint32_t frame) const {
    float wave = TFT_BREATH[frame % 120];
    return s.config.radius + 5.0f * wave + 11.0f * (float(s.level) / 1000.0f);
  }

  void ring(const OrbLayout& layout, const OrbMath& math, const RingSpec& spec) {
    if (spec.type == RingSpec::THINKING) {
      b.arc(layout.cx, layout.cy, math.core + 9.0f * math.scale, 3.2f * math.scale,
            int((s.frame * 144) % 5760), 1920, THINK_COLOR, true, 0);
    } else if (spec.type == RingSpec::JOINING) {
      b.arc(layout.cx, layout.cy, math.core + 9.0f * math.scale, 2.6f * math.scale,
            int((s.frame * 96) % 5760), 5760, THINK_COLOR, false, 12);
    } else if (spec.type == RingSpec::PROGRESS) {
      float radius = math.core + 10.0f * math.scale;
      float thickness = 3.0f * math.scale;
      b.arc(layout.cx, layout.cy, radius, thickness, -1440, 5760, TRACK, false, 0);
      int sweep = int((5760ull * spec.remaining) / std::max<uint32_t>(spec.total, 1));
      if (sweep) b.arc(layout.cx, layout.cy, radius, thickness, -1440, sweep, SPEAK_COLOR, false, 0);
    } else if (spec.type == RingSpec::FOLLOW) {
      int sweep = int((5760ull * spec.remaining) / std::max<uint32_t>(spec.total, 1));
      if (sweep) {
        b.arc(layout.cx, layout.cy, math.core + 9.0f * math.scale, 2.0f * math.scale, -1440, sweep,
              FOLLOW_COLOR, false, 0);
      }
    }
  }

  void orb(const OrbLayout& layout, const Look& look, const RingSpec& spec, bool hollow = false,
           float dim = 1.0f) {
    EyeClock& clock = *s.eyes;
    const int base = s.expression >= 0 ? s.expression : look.eyes;
    if (base != clock.target) {
      clock.previous = clock.target;
      clock.target = base;
      clock.changed = s.frame;
    }
    const bool pinned = s.eye_pin_since >= 0;
    const uint32_t since = pinned ? uint32_t(s.eye_pin_since) : s.frame - clock.changed;
    const int previous = pinned ? s.eye_pin_from : clock.previous;
    const bool asleep = face_name(look.eyes, look.sleeps, since, s.expression) == TFT_EYES_ASLEEP;
    uint16_t color = s.config.custom ? from24(s.config.color) : look.color;
    OrbMath math = b.orb(layout, color, breathing_radius(asleep ? s.frame / 2 : s.frame), hollow, dim);
    ring(layout, math, spec);
    const FaceState face =
        face_state(look.eyes, look.sleeps, previous, since, s.frame, s.level, s.expression);
    const int r16 = int(math.core * 16.0f);
    const int size16 = r16 * layout.eyes / 256;
    const uint16_t tint = hollow ? look.color : scale_color(color, 12);
    b.eyes(eye_geometry(face, layout.cx, layout.cy, r16, size16), tint);
  }

  void word(int cx, int top, const char* value, uint16_t color, int width) {
    const TftFont& pixel = TFT_FONT_PIXEL;
    if (text_width(pixel, value) <= width) {
      b.center(pixel, cx, top, value, color);
      return;
    }
    const char* lines[4];
    unsigned lengths[4];
    unsigned count = b.wrap(pixel, value, width, 2, lines, lengths, 4);
    for (unsigned i = 0; i < count; ++i) {
      char line[40];
      unsigned length = std::min<unsigned>(lengths[i], sizeof(line) - 1);
      std::memcpy(line, lines[i], length);
      line[length] = 0;
      b.center(pixel, cx, top + int(i) * 16, line, color);
    }
  }

  const char* hint_text() const {
    switch (s.hint) {
      case DisplayHint::HOLD_TO_TALK: return "Hold to talk";
      case DisplayHint::DOUBLE_TO_UNMUTE: return "Double press to unmute";
      case DisplayHint::OFFLINE: return "No connection";
      case DisplayHint::POWER_OFF: return "Release to stay on";
      case DisplayHint::NOT_APPROVED: return "Not approved";
      case DisplayHint::RELEASE_TO_APPROVE: return "Release to approve";
      case DisplayHint::SETUP: return "Keep holding for setup";
      default: return nullptr;
    }
  }

  RingSpec follow_ring() const { return {RingSpec::FOLLOW, s.follow_remaining, s.follow_total}; }

  void stage(const Look& look, const char* sub, const char* sub2, uint16_t sub_color,
             RingSpec spec = {}, bool hollow = false, float dim = 1.0f) {
    if (const char* hint = hint_text()) {
      sub = hint;
      sub2 = nullptr;
      sub_color = TEXT;
    }
    orb(STAGE, look, spec, hollow, dim);
    word(W / 2, STAGE_WORD_TOP, look.word, look.word_color, W - 2 * MARGIN);
    int top = STAGE_SUB_TOP;
    if (sub && sub[0]) {
      const char* lines[4];
      unsigned lengths[4];
      unsigned count = b.wrap(TFT_FONT_BODY, sub, W - 2 * MARGIN, 2, lines, lengths, 4);
      for (unsigned i = 0; i < count; ++i) {
        char line[160];
        unsigned length = std::min<unsigned>(lengths[i], sizeof(line) - 1);
        std::memcpy(line, lines[i], length);
        line[length] = 0;
        b.center(TFT_FONT_BODY, W / 2, top, line, sub_color);
        top += SUB_STEP;
      }
    }
    if (sub2 && sub2[0]) b.center(TFT_FONT_SMALL, W / 2, top + 4, sub2, TEXT3);
  }

  void rail(const Look& look, RingSpec spec = {}) {
    orb(RAIL, look, spec);
    const char* hint = hint_text();
    char shout[32];
    if (hint) upper(shout, sizeof(shout), hint);
    const char* word = hint ? shout : look.word;
    const uint16_t color = hint ? TEXT : look.word_color;
    const char* lines[4];
    unsigned lengths[4];
    unsigned count = b.wrap(TFT_FONT_PIXEL, word, W - MARGIN - RAIL_WORD_X, 2, lines, lengths, 4);
    const int top = RAIL.cy - 8 * int(count);
    for (unsigned i = 0; i < count; ++i) {
      b.text(TFT_FONT_PIXEL, RAIL_WORD_X, top + 16 * int(i), lines[i], lengths[i], color);
    }
  }

  struct Inner {
    int x;
    int y;
    int w;
    int fy;
  };

  void card_box(int height) {
    b.rrect(CARD_X, CARD_Y, CARD_W, height, 160, SURFACE_LINE);
    b.rrect(CARD_X + 1, CARD_Y + 1, CARD_W - 2, height - 2, 144, SURFACE);
    b.f.card = {CARD_X, CARD_Y, CARD_X + CARD_W, CARD_Y + height};
    b.f.framed = true;
  }

  Inner card_frame(const char* label, int height, int accent = NONE, int reserve = 0,
                   uint8_t icon = ICON_NONE) {
    card_box(height);
    const int x = CARD_X + PAD, y = CARD_Y + PAD, width = CARD_W - 2 * PAD;
    const TftFont& font = TFT_FONT_LABEL;
    if (icon != ICON_NONE) {
      material(x, y - 3, icon, TEXT2);
      b.text(font, x + 20, y, b.fit(font, label, width - 20 - reserve), TEXT2);
    } else if (accent != NONE) {
      b.rrect(x, y + 2, 7, 7, 56, uint16_t(accent));
      b.text(font, x + 12, y, b.fit(font, label, width - 12 - reserve), TEXT2);
    } else {
      b.text(font, x, y, b.fit(font, label, width - reserve), TEXT2);
    }
    return {x, y + 20, width, CARD_Y + height - PAD - 14};
  }

  void stage_screen() {
    const TftFont& body = TFT_FONT_BODY;
    const int width = W - 2 * MARGIN;
    const char* live = s.extras->live;
    if (s.config.link == LinkStatus::NO_WIFI) {
      stage(OFFLINE_LOOK, "Reconnecting to Wi-Fi", "Change Wi-Fi in Slate Console", TEXT2, {},
            false, 0.8f);
      return;
    }
    if (s.state == IDLE && s.config.link == LinkStatus::NO_CLOUD) {
      stage(CLOUD_LOOK, "Slate's server isn't answering", "Wi-Fi is fine. Retrying", TEXT2, {},
            false, 0.7f);
      return;
    }
    if (s.state == SLATE_LISTEN) {
      if (live[0]) {
        const char* tail = b.fit_tail(body, live, width - 2 * text_width(body, "\""));
        char quoted[96];
        std::snprintf(quoted, sizeof(quoted), "\"%s\"", tail);
        stage(LISTEN_LOOK, quoted, nullptr, TEXT);
      } else {
        stage(LISTEN_LOOK, "I'm listening", nullptr, TEXT2);
      }
    } else if (s.state == SLATE_MUTE) {
      stage(MUTED_LOOK, "Microphone is off", "Double press to turn it on", TEXT2, {}, true);
    } else if (s.state == SLATE_TRANSCRIBE) {
      stage(THINK_LOOK, b.fit(body, live[0] ? live : "Working on it", width), nullptr, TEXT2,
            {RingSpec::THINKING, 0, 0});
    } else if (s.state == SLATE_RESPOND) {
      const char* asked = s.extras->asked;
      if (asked[0]) {
        char line[128];
        std::snprintf(line, sizeof(line), "You asked: \"%s\"", asked);
        stage(SPEAK_LOOK, line, nullptr, TEXT2);
      } else {
        stage(SPEAK_LOOK, "", nullptr, TEXT2);
      }
    } else if (s.state == SLATE_ERROR) {
      stage(ERROR_LOOK, "Something went wrong", "Hold the button to try again", TEXT2);
    } else if (s.state == SLATE_FOLLOW) {
      stage(FOLLOW_LOOK, "Ask a follow-up", "No need to say \"Hey Slate\"", TEXT2, follow_ring());
    } else {
      stage(IDLE_LOOK, "Say \"Hey Slate\"", "or hold the button", TEXT2);
    }
  }

  const Look& outcome_look() const {
    switch (s.config.outcome) {
      case TurnOutcome::COMPLETED: return DONE_LOOK;
      case TurnOutcome::UNSUCCESSFUL: return FAIL_LOOK;
      case TurnOutcome::UNABLE_TO_CONTINUE: return STUCK_LOOK;
      default: return INTERRUPT_LOOK;
    }
  }

  const Look& content_look() const {
    if (s.state == SLATE_FOLLOW) return FOLLOW_LOOK;
    if (s.config.outcome != TurnOutcome::NONE) return outcome_look();
    if (s.content == Content::CARD && s.extras->card.kind == CardKind::CONFIRM) return CONFIRM_LOOK;
    switch (s.state) {
      case SLATE_LISTEN: return LISTEN_LOOK;
      case SLATE_MUTE: return MUTED_LOOK;
      case SLATE_TRANSCRIBE: return THINK_LOOK;
      case SLATE_RESPOND: return SPEAK_LOOK;
      case SLATE_ERROR: return ERROR_LOOK;
      default: return IDLE_LOOK;
    }
  }

  void note_card(int height) {
    const TftFont& title = TFT_FONT_TITLE;
    Inner in = card_frame("NOTE", height);
    const int bottom = CARD_Y + height - PAD;
    int lines = std::max(1, (bottom - (in.y + 6)) / line_step(title, 4));
    b.paragraph(title, in.x, in.y + 6, s.config.text, in.w, TEXT, unsigned(lines), 4);
  }

  void approval_card(int height) {
    Inner in = card_frame("APPROVE THIS?", height, SPEAK_COLOR);
    const int lines = std::max(1, (in.fy - 6 - (in.y + 2)) / line_step(TFT_FONT_TITLE, 4));
    const char* body = s.config.text[0] ? s.config.text : "Waiting for your OK";
    b.paragraph(TFT_FONT_TITLE, in.x, in.y + 2, body, in.w, TEXT, unsigned(lines), 4);
    b.text(TFT_FONT_SMALL, in.x, in.fy,
           s.config.approval_voice ? "Say yes or hold the button"
                                   : "Hold to approve, tap to decline",
           TEXT3);
  }

  void outcome_card(int height) {
    const TftFont& title_font = TFT_FONT_TITLE;
    const TftFont& body = TFT_FONT_BODY;
    const TftFont& small = TFT_FONT_SMALL;
    const DisplayOutcomeText& given = s.extras->outcome;
    const char* label = "COMPLETED";
    const char* title = "All done";
    const char* detail = "";
    const char* footer = "Ask me for something new";
    switch (s.config.outcome) {
      case TurnOutcome::UNSUCCESSFUL:
        label = "DIDN'T WORK";
        title = "That didn't work";
        footer = "Say \"try again\" to retry";
        break;
      case TurnOutcome::UNABLE_TO_CONTINUE:
        label = "NEEDS YOU";
        title = "I can't continue";
        footer = "Check the Slate app";
        break;
      case TurnOutcome::INTERRUPTED:
        label = "CONNECTION DROPPED";
        title = "Request stopped";
        detail = "The connection dropped before this finished, so it may not be done.";
        footer = "Check the Slate app";
        break;
      default: break;
    }
    const bool interrupted = s.config.outcome == TurnOutcome::INTERRUPTED;
    char upper_label[sizeof(given.label)];
    upper(upper_label, sizeof(upper_label), given.label);
    if (!interrupted && upper_label[0]) label = upper_label;
    if (!interrupted && given.title[0]) title = given.title;
    if (!interrupted && given.detail[0]) detail = given.detail;
    if (!interrupted && given.footer[0]) footer = given.footer;
    const Look& look = outcome_look();
    Inner in = card_frame(label, height, look.color);
    int yy = b.paragraph(title_font, in.x, in.y + 2, title, in.w, TEXT, 2);
    const bool chip = s.config.outcome == TurnOutcome::COMPLETED && given.verified;
    const int bottom = in.fy - (chip ? 30 : 6);
    const int lines = (bottom - (yy + 6)) / line_step(body, 3);
    if (detail[0] && lines > 0) b.paragraph(body, in.x, yy + 6, detail, in.w, TEXT2, unsigned(lines));
    if (chip) {
      const char* verified = "Verified";
      int cw = text_width(small, verified) + 26;
      b.rrect(in.x, in.fy - 26, cw, 20, 160, scale_color(DONE_COLOR, 22));
      int colors[10] = {DONE_COLOR, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
      b.icon(in.x + 6, in.fy - 23, TFT_ICON_CHECK_14, colors);
      b.text(small, in.x + 21, in.fy - 23, verified, DONE_COLOR);
    }
    b.text(small, in.x, in.fy, b.fit(small, footer, in.w), TEXT3);
  }

  void weather_colors(int* colors, uint16_t cut) {
    for (int i = 0; i < 10; ++i) colors[i] = NONE;
    for (int i = 0; i < 7; ++i) colors[i] = WEATHER_COLORS[i];
    colors[TFT_WEATHER_CUT_ROLE] = cut;
  }

  void answer_card(const CardAnswer& data, int height) {
    char label[sizeof(data.label)];
    upper(label, sizeof(label), data.label);
    Inner in = card_frame(label[0] ? label : "QUICK ANSWER", height);
    if (text_width(TFT_FONT_BIG, data.value) <= in.w) {
      b.text(TFT_FONT_BIG, in.x - 1, in.y + 6, data.value, TEXT);
    } else {
      b.text(TFT_FONT_TITLE, in.x, in.y + 18, b.fit(TFT_FONT_TITLE, data.value, in.w), TEXT);
    }
    if (data.sub[0]) b.text(TFT_FONT_BODY, in.x, in.y + 60, b.fit(TFT_FONT_BODY, data.sub, in.w), TEXT2);
    const int lines = std::min(2, (in.fy - (in.y + 92)) / line_step(TFT_FONT_TITLE, 3));
    if (data.title[0] && lines > 0) {
      b.paragraph(TFT_FONT_TITLE, in.x, in.y + 92, data.title, in.w, TEXT, unsigned(lines));
    }
    if (data.source[0]) {
      b.text(TFT_FONT_SMALL, in.x, in.fy, b.fit(TFT_FONT_SMALL, data.source, in.w), TEXT3);
    }
  }

  void weather_card(const CardWeather& data, int height) {
    char label[sizeof(data.place)];
    upper(label, sizeof(label), data.place);
    Inner in = card_frame(label, height);
    int colors[10];
    weather_colors(colors, SURFACE);
    b.icon(in.x - 2, in.y + 2, *TFT_WEATHER_48[unsigned(data.sky)], colors);
    char value[16];
    degrees(value, sizeof(value), data.temp);
    char high[16], low[16];
    char number[12];
    degrees(number, sizeof(number), data.high);
    std::snprintf(high, sizeof(high), "H %s", number);
    degrees(number, sizeof(number), data.low);
    std::snprintf(low, sizeof(low), "L %s", number);
    const int side = std::max(text_width(TFT_FONT_SMALL, high), text_width(TFT_FONT_SMALL, low)) + 6;
    if (text_width(TFT_FONT_BIG, value) <= in.w - 54 - side) {
      b.text(TFT_FONT_BIG, in.x + 54, in.y - 2, value, TEXT);
    } else {
      b.text(TFT_FONT_TITLE, in.x + 54, in.y + 12, b.fit(TFT_FONT_TITLE, value, in.w - 54 - side), TEXT);
    }
    b.text(TFT_FONT_BODY, in.x + 54, in.y + 46, b.fit(TFT_FONT_BODY, data.text, in.w - 54), TEXT2);
    b.right(TFT_FONT_SMALL, in.x + in.w, in.y + 4, high, TEXT2);
    b.right(TFT_FONT_SMALL, in.x + in.w, in.y + 22, low, TEXT3);
    const int top = in.y + 76;
    const unsigned hours = std::min<unsigned>(data.hours, 4);
    if (hours && top + 70 <= CARD_Y + height) {
      const int col = in.w / 4;
      b.fill(in.x, top - 10, in.w, 1, SURFACE_LINE);
      for (unsigned i = 0; i < hours; ++i) {
        const CardHour& hour = data.hour[i];
        const int cx = in.x + int(i) * col + col / 2;
        b.center(TFT_FONT_SMALL, cx, top, hour.at, TEXT3);
        b.icon(cx - 16, top + 16, *TFT_WEATHER_32[unsigned(hour.sky)], colors);
        degrees(number, sizeof(number), hour.temp);
        b.center(TFT_FONT_BODY, cx, top + 54, number, TEXT);
      }
    }
  }

  void list_card(const CardList& data, int height) {
    char label[sizeof(data.label)];
    upper(label, sizeof(label), data.label);
    Inner in = card_frame(label, height);
    const int rows = (CARD_Y + height - PAD - (in.y + 4) + 10) / LIST_STEP;
    const unsigned count = std::min<unsigned>(std::min<unsigned>(data.count, 3), unsigned(std::max(rows, 0)));
    for (unsigned i = 0; i < count; ++i) {
      const CardItem& item = data.items[i];
      uint16_t color = item.tone == Tone::OK ? DONE_COLOR : item.tone == Tone::WARN ? STUCK_COLOR : THINK_COLOR;
      const int ty = in.y + 4 + int(i) * LIST_STEP;
      b.rrect(in.x, ty + 2, 3, 38, 24, color);
      if (item.lead[0]) b.text(TFT_FONT_SMALL, in.x + 10, ty, item.lead, color);
      b.text(TFT_FONT_BODY, in.x + 10, ty + 15, b.fit(TFT_FONT_BODY, item.title, in.w - 10), TEXT);
      if (item.sub[0]) {
        b.text(TFT_FONT_SMALL, in.x + 10, ty + 33, b.fit(TFT_FONT_SMALL, item.sub, in.w - 10), TEXT3);
      }
    }
  }

  void bar(int x, int y, int w, int h, int filled, uint16_t color) {
    b.rrect(x, y, w, h, h * 8, TRACK);
    b.rrect(x, y, std::max(h, filled), h, h * 8, color);
  }

  void timer_card(int height) {
    const CardTimer& timer = s.extras->timer_card;
    char label[sizeof(timer.label)];
    upper(label, sizeof(label), timer.label);
    const uint32_t total = std::max<uint32_t>(1, timer.total_s);
    char of[20], whole[12];
    clock_text(whole, sizeof(whole), total);
    std::snprintf(of, sizeof(of), "of %s", whole);
    Inner in = card_frame(label[0] ? label : "TIMER", height, SPEAK_COLOR,
                          text_width(TFT_FONT_SMALL, of) + 8);
    const uint32_t remaining = std::min(s.timer_remaining, total);
    char value[16];
    clock_text(value, sizeof(value), remaining);
    if (text_width(TFT_FONT_HUGE, value) <= in.w + 2) b.text(TFT_FONT_HUGE, in.x - 2, in.y + 6, value, TEXT);
    else b.text(TFT_FONT_BIG, in.x - 1, in.y + 14, value, TEXT);
    bar(in.x, in.y + 86, in.w, 8, int((uint64_t(in.w) * (total - remaining) + total / 2) / total),
        SPEAK_COLOR);
    if (timer.rings_at[0]) {
      char rings[24];
      std::snprintf(rings, sizeof(rings), "Rings at %s", timer.rings_at);
      b.text(TFT_FONT_BODY, in.x, in.y + 104, rings, TEXT2);
    }
    b.right(TFT_FONT_SMALL, in.x + in.w, in.y - 20, of, TEXT3);
    if (in.fy - (in.y + 104 + 20) >= 10) {
      b.text(TFT_FONT_SMALL, in.x, in.fy, "Say \"stop the timer\" to cancel", TEXT3);
    }
  }

  void task_card(const CardTask& data, int height) {
    Inner in = card_frame("IN THE BACKGROUND", height, THINK_COLOR);
    int ty = b.paragraph(TFT_FONT_TITLE, in.x, in.y + 2, data.title, in.w, TEXT, 2);
    const unsigned count = std::min<unsigned>(data.count, 3);
    for (unsigned i = 0; i < count; ++i) {
      const int sy = ty + 6 + int(i) * 24;
      if (sy + 20 > in.fy) break;
      const CardStep& step = data.steps[i];
      uint16_t color;
      if (step.state == StepState::DONE) {
        int colors[10] = {DONE_COLOR, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
        b.icon(in.x, sy + 2, TFT_ICON_CHECK_14, colors);
        color = TEXT2;
      } else if (step.state == StepState::ACTIVE) {
        b.rrect(in.x + 3, sy + 5, 8, 8, 64, THINK_COLOR);
        color = TEXT;
      } else {
        b.rrect(in.x + 3, sy + 5, 8, 8, 64, TEXT3);
        b.rrect(in.x + 4, sy + 6, 6, 6, 48, SURFACE);
        color = TEXT3;
      }
      b.text(TFT_FONT_BODY, in.x + 22, sy, b.fit(TFT_FONT_BODY, step.text, in.w - 22), color);
    }
    if (data.since[0]) {
      char since[24];
      std::snprintf(since, sizeof(since), "Started at %s", data.since);
      b.text(TFT_FONT_SMALL, in.x, in.fy, since, TEXT3);
    }
  }

  void confirm_card(const CardConfirm& data, int height) {
    char label[sizeof(data.action)];
    upper(label, sizeof(label), data.action);
    Inner in = card_frame(label, height, SPEAK_COLOR);
    char to[40];
    std::snprintf(to, sizeof(to), "To %s", data.to);
    b.text(TFT_FONT_TITLE, in.x, in.y + 2, b.fit(TFT_FONT_TITLE, to, in.w), TEXT);
    const int lift = height < CARD_H ? 20 : 0;
    const int bx = in.x, by = in.y + 32, bw = in.w, bh = 66 - lift;
    b.rrect(bx, by, bw, bh, 128, TRACK);
    b.paragraph(TFT_FONT_BODY, bx + 10, by + 8, data.body, bw - 20, TEXT, lift ? 2 : 3);
    const uint32_t total = std::max<uint32_t>(1, data.expires_in_s);
    const uint32_t remaining = std::min<uint32_t>(s.confirm_remaining, 120);
    bar(in.x, in.y + 110 - lift, in.w, 6, int((uint64_t(in.w) * remaining + total / 2) / total),
        SPEAK_COLOR);
    b.text(TFT_FONT_BODY, in.x, in.y + 124 - lift, "Say \"yes, send it\"", TEXT);
    char value[12];
    clock_text(value, sizeof(value), remaining);
    b.right(TFT_FONT_BODY, in.x + in.w, in.y + 124 - lift, value, SPEAK_COLOR);
    if (in.fy - (in.y + 124 - lift + 20) >= 0) {
      b.text(TFT_FONT_SMALL, in.x, in.fy, "Press the button to cancel", TEXT3);
    }
  }

  void glance_screen() {
    const DisplayGlance& glance = s.extras->glance_card;
    const int x = GLANCE_X, y = CARD_Y, width = W - MARGIN - GLANCE_X;
    b.text(TFT_FONT_HUGE, x - 2, y, s.clock_text, TEXT);
    b.text(TFT_FONT_BODY, x + text_width(TFT_FONT_HUGE, s.clock_text) + 4, y + 36, s.meridiem, TEXT2);
    b.text(TFT_FONT_BODY, x, y + 68, b.fit(TFT_FONT_BODY, s.date, width), TEXT2);
    if (glance.weather) {
      int colors[10];
      weather_colors(colors, BG);
      b.fill(x, y + 96, width, 1, SURFACE_LINE);
      b.icon(x - 2, y + 102, *TFT_WEATHER_32[unsigned(glance.sky)], colors);
      char temp[12];
      degrees(temp, sizeof(temp), glance.temp);
      b.text(TFT_FONT_TITLE, x + 36, y + 106, temp, TEXT);
      const int tx = x + 36 + text_width(TFT_FONT_TITLE, temp) + 8;
      b.text(TFT_FONT_BODY, tx, y + 110, b.fit(TFT_FONT_BODY, glance.text, W - MARGIN - tx), TEXT2);
    }
    if (glance.next) {
      b.fill(x, y + 140, width, 1, SURFACE_LINE);
      b.rrect(x + 1, y + 152, 4, 32, 32, THINK_COLOR);
      char next[24];
      std::snprintf(next, sizeof(next), "NEXT  %s", glance.at);
      b.text(TFT_FONT_SMALL, x + 14, y + 148, b.fit(TFT_FONT_SMALL, next, width - 14), TEXT3);
      b.text(TFT_FONT_BODY, x + 14, y + 165, b.fit(TFT_FONT_BODY, glance.title, width - 14), TEXT);
    }
  }


  void material(int x, int y, uint8_t icon, uint16_t color, bool large = false) {
    if (icon >= TFT_MATERIAL_COUNT) return;
    int colors[10] = {color, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
    b.icon(x, y, large ? *TFT_MATERIAL_32[icon] : *TFT_MATERIAL_16[icon], colors);
  }

  static uint16_t tone_color(VizTone tone) {
    switch (tone) {
      case VizTone::UP: return DONE_COLOR;
      case VizTone::DOWN: return FAIL_COLOR;
      case VizTone::INFO: return LISTEN_COLOR;
      case VizTone::ACCENT: return SPEAK_COLOR;
      default: return TEXT2;
    }
  }

  static uint8_t trend_icon(VizTone tone) {
    const char* name = tone == VizTone::UP ? "trending_up"
                       : tone == VizTone::DOWN ? "trending_down"
                       : tone == VizTone::FLAT ? "trending_flat" : nullptr;
    if (!name) return ICON_NONE;
    for (uint8_t i = 0; i < TFT_MATERIAL_COUNT; ++i) {
      if (!std::strcmp(TFT_MATERIAL_NAMES[i], name)) return i;
    }
    return ICON_NONE;
  }

  static uint8_t icon_named(const char* name) {
    for (uint8_t i = 0; i < TFT_MATERIAL_COUNT; ++i) {
      if (!std::strcmp(TFT_MATERIAL_NAMES[i], name)) return i;
    }
    return ICON_NONE;
  }

  static uint16_t text_on(uint16_t color) {
    const int r = color >> 11, g = (color >> 5) & 63, bl = color & 31;
    const int light = r * 8 * 299 + g * 4 * 587 + bl * 8 * 114;
    return light > 140000 ? BG : TEXT;
  }

  void footer_line(int x, int fy, int w, const char* text) {
    if (text[0]) b.text(TFT_FONT_SMALL, x, fy, b.fit(TFT_FONT_SMALL, text, w), TEXT3);
  }

  void trend(int x, int top, const char* change, VizTone tone) {
    if (!change[0]) return;
    const uint16_t color = tone_color(tone);
    const uint8_t icon = trend_icon(tone);
    if (icon != ICON_NONE) {
      material(x, top, icon, color);
      x += 19;
    }
    b.text(TFT_FONT_BODY, x, top, change, color);
  }

  void chart_card(const CardChart& data, int height) {
    const TftFont& small = TFT_FONT_SMALL;
    char label[sizeof(data.label)];
    upper(label, sizeof(label), data.label);
    Inner in = card_frame(label, height, NONE, 0, data.icon);
    const int x = in.x, y = in.y, w = in.w;
    int bottom = CARD_Y + height - PAD;
    int top = y + 2;
    if (data.value[0] || data.change[0]) {
      if (data.value[0]) b.text(TFT_FONT_TITLE, x, y - 2, b.fit(TFT_FONT_TITLE, data.value, w / 2 + 20), TEXT);
      if (data.change[0]) {
        const uint16_t color = tone_color(data.tone);
        const int width = text_width(TFT_FONT_BODY, data.change);
        const uint8_t icon = trend_icon(data.tone);
        const int left = x + w - width - (icon != ICON_NONE ? 19 : 0);
        if (icon != ICON_NONE) material(left, y + 3, icon, color);
        b.text(TFT_FONT_BODY, x + w - width, y + 2, data.change, color);
      }
      top = y + 30;
    }
    if (data.source[0]) {
      footer_line(x, in.fy, w, data.source);
      bottom = in.fy - 6;
    }
    if (data.x_count) bottom -= 18;
    int gutter = -6;
    for (unsigned i = 0; i < data.y_count; ++i) gutter = std::max(gutter, text_width(small, data.y[i].text));
    gutter += 6;
    const int pw = w - gutter, ph = bottom - top;
    if (pw < 8 || ph < 8) return;
    for (unsigned i = 0; i < data.y_count; ++i) {
      const int row = top + plot_row(data.y[i].at, ph);
      b.fill(x, row, pw, 1, SURFACE_LINE);
      const int label_top = std::min(std::max(row - 7, top - 4), bottom - 12);
      b.right(small, x + w, label_top, data.y[i].text, TEXT3);
    }
    int edge = x - 6;
    for (unsigned i = 0; i < data.x_count; ++i) {
      const int width = text_width(small, data.x[i].text);
      const int cx = x + (data.x[i].at * (pw - 1)) / 1000;
      const int left = std::min(std::max(cx - floor_div(width, 2), x), x + pw - width);
      if (left < edge + 6) continue;
      b.text(small, left, bottom + 4, data.x[i].text, TEXT3);
      edge = left + width;
    }
    if (data.style == ChartStyle::BAR) {
      const CardSeries& series = data.series[0];
      const uint16_t color = series.toned ? tone_color(series.tone) : tone_color(data.tone);
      const int n = series.count;
      if (!n) return;
      const int slot16 = pw * 16 / n;
      const int bw = std::max(2, (slot16 * 3 / 5) / 16);
      for (int i = 0; i < n; ++i) {
        const int bx = x + floor_div(i * slot16 + floor_div(slot16 - bw * 16, 2), 16);
        const int bh = std::max(2, (int(series.points[i]) * ph + 500) / 1000);
        uint16_t shade_color = color;
        if (data.highlight >= 0 && i != data.highlight) shade_color = scale_color(color, 45);
        b.rrect(bx, top + ph - bh, bw, bh, std::min(32, bw * 8), shade_color);
      }
      return;
    }
    for (unsigned i = 0; i < data.series_count && i < 2; ++i) {
      const CardSeries& series = data.series[i];
      const uint16_t color = series.toned ? tone_color(series.tone)
                             : i == 0      ? tone_color(data.tone)
                                           : TEXT2;
      const bool area = data.style == ChartStyle::AREA && i == 0;
      b.plot(x, top, pw, ph, series.points, series.count, color, 14, area, i == 0 ? data.base : -1);
    }
  }

  void stat_card(const CardStat& data, int height) {
    char label[sizeof(data.label)];
    upper(label, sizeof(label), data.label);
    Inner in = card_frame(label, height, NONE, 0, data.icon);
    const int x = in.x, y = in.y, w = in.w;
    int bottom = CARD_Y + height - PAD;
    if (text_width(TFT_FONT_BIG, data.value) <= w) {
      b.text(TFT_FONT_BIG, x - 1, y + 2, data.value, TEXT);
    } else {
      b.text(TFT_FONT_TITLE, x, y + 14, b.fit(TFT_FONT_TITLE, data.value, w), TEXT);
    }
    int row = y + 52;
    if (data.change[0]) {
      trend(x, row, data.change, data.tone);
      row += 22;
    }
    if (data.sub[0]) {
      b.text(TFT_FONT_BODY, x, row, b.fit(TFT_FONT_BODY, data.sub, w), TEXT2);
      row += 22;
    }
    if (data.source[0]) {
      footer_line(x, in.fy, w, data.source);
      bottom = in.fy - 8;
    }
    if (data.spark_count && bottom - (row + 4) >= 16) {
      const uint16_t color = tone_color(data.tone);
      b.plot(x, row + 4, w, bottom - (row + 4), data.spark, data.spark_count, color, 12, true, -1);
    }
  }

  void crest(int cx, int cy, const CardSide& side) {
    const uint16_t color = side.colored ? side.color : TEXT3;
    constexpr int crest = 44, ring = 3, inner = crest - 2 * ring;
    const int half = crest / 2;
    b.rrect(cx - half, cy - half, crest, crest, crest * 8, SURFACE_LINE);
    b.rrect(cx - half + ring, cy - half + ring, inner, inner, inner * 8, color);
    b.center(TFT_FONT_BODY, cx, cy - 9, side.abbr, text_on(color));
  }

  void score_card(const CardScore& data, int height) {
    const TftFont& small = TFT_FONT_SMALL;
    const int reserve = text_width(small, data.status) + (data.live ? 12 : 0) + 8;
    char label[sizeof(data.league)];
    upper(label, sizeof(label), data.league);
    Inner in = card_frame(label, height, NONE, reserve, data.icon);
    const int x = in.x, y = in.y, w = in.w;
    const uint16_t status_color = data.live ? FAIL_COLOR : TEXT2;
    const int sx = x + w - text_width(small, data.status);
    b.text(small, sx, y - 21, data.status, status_color);
    if (data.live) b.rrect(sx - 10, y - 16, 6, 6, 48, FAIL_COLOR);
    const int cy = y + 22;
    crest(x + 22, cy, data.home);
    crest(x + w - 22, cy, data.away);
    const int middle = x + w / 2;
    const int room = w - 2 * 44 - 12;
    if (data.home.score >= 0 && data.away.score >= 0) {
      char text[16];
      std::snprintf(text, sizeof(text), "%d - %d", data.home.score, data.away.score);
      if (text_width(TFT_FONT_BIG, text) <= room) {
        b.center(TFT_FONT_BIG, middle, y - 2, text, TEXT);
      } else {
        b.center(TFT_FONT_TITLE, middle, y + 12, b.fit(TFT_FONT_TITLE, text, room), TEXT);
      }
    } else {
      b.center(TFT_FONT_TITLE, middle, y + 12, "vs", TEXT3);
    }
    const int names_top = y + 50;
    const int half = w / 2 - 6;
    b.text(small, x, names_top, b.fit(small, data.home.name, half), TEXT2);
    b.right(small, x + w, names_top, b.fit(small, data.away.name, half), TEXT2);
    const char* source = data.source[0] ? data.source : data.note;
    int bottom = CARD_Y + height - PAD;
    if (source[0]) {
      footer_line(x, in.fy, w, source);
      bottom = in.fy - 4;
    }
    if (!data.event_count) return;
    const int divider = y + 70;
    b.fill(x, divider, w, 1, SURFACE_LINE);
    const int rows = floor_div(bottom - (divider + 6), 17);
    const CardEvent* sides[2][SCORE_EVENTS];
    unsigned counts[2] = {0, 0};
    for (unsigned i = 0; i < data.event_count; ++i) {
      const unsigned side = data.events[i].side == Side::HOME ? 0 : 1;
      sides[side][counts[side]++] = &data.events[i];
    }
    for (int i = 0; i < std::min(rows, 3); ++i) {
      const int top = divider + 6 + i * 17;
      for (unsigned key = 0; key < 2; ++key) {
        if (unsigned(i) >= counts[key]) continue;
        const CardEvent& event = *sides[key][i];
        const bool red = event.kind == EventKind::RED_CARD;
        const char* text = b.fit(small, event.text, half - (red ? 10 : 0));
        const int width = text_width(small, text);
        if (key == 0) {
          int left = x;
          if (red) {
            b.rrect(left, top + 2, 6, 9, 16, FAIL_COLOR);
            left += 10;
          }
          b.text(small, left, top, text, TEXT);
        } else {
          const int left = x + w - width;
          if (red) b.rrect(left - 10, top + 2, 6, 9, 16, FAIL_COLOR);
          b.text(small, left, top, text, TEXT);
        }
      }
    }
  }

  void table_card(const CardTable& data, int height) {
    const TftFont& small = TFT_FONT_SMALL;
    const TftFont& body = TFT_FONT_BODY;
    char label[sizeof(data.label)];
    upper(label, sizeof(label), data.label);
    Inner in = card_frame(label, height, NONE, 0, data.icon);
    const int x = in.x, y = in.y, w = in.w;
    int bottom = CARD_Y + height - PAD;
    if (data.source[0]) {
      footer_line(x, in.fy, w, data.source);
      bottom = in.fy - 2;
    }
    const unsigned n = data.column_count;
    if (!n) return;
    int widths[TABLE_COLUMNS];
    bool any_spark = false, any_color = false;
    for (unsigned j = 0; j < n; ++j) {
      int natural = text_width(small, data.columns[j].text);
      for (unsigned i = 0; i < data.row_count; ++i) {
        natural = std::max(natural, text_width(body, data.rows[i].cells[j]));
      }
      widths[j] = std::min(natural, 72);
    }
    for (unsigned i = 0; i < data.row_count; ++i) {
      any_spark |= data.rows[i].spark_count > 0;
      any_color |= data.rows[i].colored;
    }
    const int first = std::min(widths[0], 48);
    int spark = any_spark ? 30 + 8 : 0;
    const int dot = any_color ? 12 : 0;
    int rest = 8 * int(n - 1);
    for (unsigned j = 1; j < n; ++j) rest += widths[j];
    if (w - rest - dot - spark < first) spark = 0;
    widths[0] = std::max(0, w - rest - dot - spark);
    int positions[TABLE_COLUMNS];
    int edge = x + w;
    for (int j = int(n) - 1; j >= 1; --j) {
      positions[j] = edge - widths[j];
      edge = positions[j] - 8;
    }
    positions[0] = x + dot;
    const int spark_x = x + dot + widths[0] + 8;
    auto put = [&](const TftFont& font, unsigned j, int top, const char* text, uint16_t color) {
      if (!widths[j]) return;
      const char* shown = b.fit(font, text, widths[j]);
      if (!shown[0]) return;
      if (j > 0 && !data.columns[j].left) b.right(font, positions[j] + widths[j], top, shown, color);
      else b.text(font, positions[j], top, shown, color);
    };
    for (unsigned j = 0; j < n; ++j) {
      if (data.columns[j].text[0]) put(small, j, y - 1, data.columns[j].text, TEXT3);
    }
    const int count = std::max(0, floor_div(bottom - (y + 16), 19));
    for (unsigned i = 0; i < data.row_count && int(i) < count; ++i) {
      const CardRow& row = data.rows[i];
      const int top = y + 16 + int(i) * 19;
      if (row.mark) b.rrect(x - 6, top - 1, w + 12, 19, 64, TRACK);
      if (row.colored) b.rrect(x, top + 5, 8, 8, 64, row.color);
      for (unsigned j = 0; j < n; ++j) {
        uint16_t color = TEXT;
        if (j == n - 1 && j > 0 && row.toned) color = tone_color(row.tone);
        put(body, j, top, row.cells[j], color);
      }
      if (spark && row.spark_count) {
        b.plot(spark_x, top + 2, 30, 14, row.spark, row.spark_count, tone_color(row.tone), 12, false, -1);
      }
    }
  }

  void image_card(const CardImage& data, int height) {
    const TftFont& small = TFT_FONT_SMALL;
    BitmapView view{};
    const bool ready = bitmap_view(data.slot, data.generation, view) && view.w == data.w &&
                       view.h == data.h && view.frames == data.frames;
    unsigned frame = 0;
    if (ready && data.frames > 1) {
      const uint64_t now = display_ms();
      const uint64_t elapsed = now > s.extras->card_ms ? now - s.extras->card_ms : 0;
      frame = unsigned((elapsed * data.fps / 1000) % data.frames);
    }
    const int iw = data.w, ih = data.h;
    if (data.layout == ImageLayout::ART) {
      char label[sizeof(data.title)];
      upper(label, sizeof(label), data.title);
      Inner in = card_frame(label[0] ? label : "PIXEL ART", height, NONE, 0, icon_named("palette"));
      const int x = in.x, y = in.y, w = in.w;
      int bottom = CARD_Y + height - PAD;
      const char* line = data.caption[0] ? data.caption : data.source;
      if (line[0]) {
        b.text(small, x, in.fy, b.fit(small, line, w), TEXT2);
        bottom = in.fy - 6;
      }
      if (!ready) return;
      const int top = y + 2, room = bottom - top;
      const int scale = std::max(1, std::min<int>(std::min<int>(data.scale, w / iw), floor_div(room, ih)));
      const int dx = x + floor_div(w - iw * scale, 2);
      const int dy = top + std::max(0, floor_div(room - ih * scale, 2));
      b.bitmap(dx, dy, view, frame, scale, data.clear, false, {x, top, x + w, bottom}, data.generation);
      return;
    }
    card_box(height);
    if (ready) {
      const int dw = iw * data.scale, dh = ih * data.scale;
      const int dx = CARD_X + floor_div(CARD_W - dw, 2);
      const int dy = CARD_Y + std::max(0, floor_div(height - dh, 2));
      const bool full = dw >= CARD_W && dh >= height;
      b.bitmap(dx, dy, view, frame, data.scale, data.clear, full,
               {CARD_X, CARD_Y, CARD_X + CARD_W, CARD_Y + height}, data.generation);
    }
    if (!(data.title[0] || data.caption[0] || data.source[0])) return;
    b.shade(CARD_X, CARD_Y + height - 56, CARD_W, 56, 0, 52, BG);
    const int x = CARD_X + PAD, w = CARD_W - 2 * PAD;
    const char* first = data.title[0] ? data.title : data.caption;
    const char* second = data.title[0] ? (data.caption[0] ? data.caption : data.source) : data.source;
    const TftFont& first_font = data.title[0] ? TFT_FONT_BODY : small;
    if (first[0]) b.text(first_font, x, CARD_Y + height - 42, b.fit(first_font, first, w), TEXT);
    if (second[0]) b.text(small, x, CARD_Y + height - 22, b.fit(small, second, w), TEXT2);
  }

  void pairing_card(int height) {
    Inner in = card_frame("BLUETOOTH PAIRING", height);
    char code[12];
    std::snprintf(code, sizeof(code), "%03d %03d", int(s.pairing / 1000), int(s.pairing % 1000));
    if (text_width(TFT_FONT_BIG, code) > in.w) std::snprintf(code, sizeof(code), "%06d", int(s.pairing));
    b.text(TFT_FONT_BODY, in.x, in.y + 4, "Type this code in", TEXT2);
    b.text(TFT_FONT_BIG, in.x - 1, in.y + 34, code, TEXT);
    b.text(TFT_FONT_BODY, in.x, in.y + 94, "Slate Console.", TEXT2);
    if (in.fy - (in.y + 94 + 20) >= 0) {
      int colors[10] = {LISTEN_COLOR, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE, NONE};
      b.icon(in.x, in.fy - 3, TFT_ICON_BLUETOOTH, colors);
      b.text(TFT_FONT_SMALL, in.x + 18, in.fy, "Waiting for your laptop", TEXT3);
    }
  }

  void offline_strip() {
    const int y = H - STRIP_H;
    b.fill(0, y, W, STRIP_H, DANGER_BG);
    int colors[10] = {TEXT2, TEXT2, TEXT2, NONE, NONE, NONE, NONE, NONE, NONE, FAIL_COLOR};
    b.icon(MARGIN + 2, y + 7, TFT_ICON_WIFI_14, colors);
    b.text(TFT_FONT_SMALL, MARGIN + 24, y + 6,
           s.config.link == LinkStatus::NO_WIFI ? "No Wi-Fi. Reconnecting"
                                                : "Can't reach Slate. Retrying",
           TEXT);
  }

  void mic_ring() {
    b.fill(0, 0, W, RING, LISTEN_COLOR);
    b.fill(0, H - RING, W, RING, LISTEN_COLOR);
    b.fill(0, RING, RING, H - 2 * RING, LISTEN_COLOR);
    b.fill(W - RING, RING, RING, H - 2 * RING, LISTEN_COLOR);
  }

  void build() {
    const bool rail_screen = s.content != Content::NONE || s.pairing >= 0 || s.config.approval;
    const bool strip = s.config.link != LinkStatus::ONLINE && rail_screen;
    const int height = strip ? STRIP_CARD_H : CARD_H;
    const bool glance = !rail_screen && s.glance;
    if (s.pairing >= 0) {
      rail(PAIRING_LOOK);
      pairing_card(height);
    } else if (s.config.approval) {
      rail(CONFIRM_LOOK);
      approval_card(height);
    } else if (s.content != Content::NONE) {
      const Look& look = content_look();
      RingSpec spec{};
      const bool timer_shown = s.content == Content::CARD && s.extras->card.kind == CardKind::TIMER;
      if (s.state == SLATE_FOLLOW) {
        spec = follow_ring();
      } else if (timer_shown) {
        spec = {RingSpec::PROGRESS, s.timer_remaining, std::max<uint32_t>(1, s.extras->timer_card.total_s)};
      } else if (&look == &THINK_LOOK) {
        spec = {RingSpec::THINKING, 0, 0};
      }
      rail(look, spec);
      if (s.content == Content::NOTE) {
        note_card(height);
      } else if (s.content == Content::OUTCOME) {
        outcome_card(height);
      } else {
        const DisplayCard& card = s.extras->card;
        switch (card.kind) {
          case CardKind::ANSWER: answer_card(card.answer, height); break;
          case CardKind::WEATHER: weather_card(card.weather, height); break;
          case CardKind::LIST: list_card(card.list, height); break;
          case CardKind::TIMER: timer_card(height); break;
          case CardKind::TASK: task_card(card.task, height); break;
          case CardKind::CONFIRM: confirm_card(card.confirm, height); break;
          case CardKind::CHART: chart_card(card.chart, height); break;
          case CardKind::STAT: stat_card(card.stat, height); break;
          case CardKind::SCORE: score_card(card.score, height); break;
          case CardKind::TABLE: table_card(card.table, height); break;
          case CardKind::IMAGE: image_card(card.image, height); break;
          default: break;
        }
      }
    } else if (glance) {
      rail(IDLE_LOOK);
      glance_screen();
    } else {
      stage_screen();
    }
    status_bar(!glance);
    if (strip) offline_strip();
    if (s.config.mic_live) mic_ring();
  }
};

std::atomic<int> pinned_level{-1};
std::atomic<int> pinned_eye_since{-1};
std::atomic<int> pinned_eye_from{-1};
std::atomic<unsigned> overflows{0};

uint64_t elapsed_s(uint64_t now, uint64_t since) { return now > since ? (now - since) / 1000 : 0; }

bool card_visible(const DisplayExtras& e, SlateState state, uint64_t now, uint32_t timer_remaining,
                  uint32_t confirm_remaining, bool timer, uint8_t tasks) {
  switch (e.card.kind) {
    case CardKind::NONE: return false;
    case CardKind::TIMER: return timer;
    case CardKind::CONFIRM: return confirm_remaining > 0;
    case CardKind::TASK:
      if (tasks > 0) return true;
      [[fallthrough]];
    default: {
      uint32_t ttl = e.card.ttl_s ? e.card.ttl_s : 60;
      return state == SLATE_RESPOND || elapsed_s(now, e.card_ms) < ttl;
    }
  }
}

void make_scene(Scene& s, SlateState state, uint32_t frame, const DisplayExtras& extras) {
  s.state = state;
  display_snapshot(s.config);
  s.device = display_device();
  s.extras = &extras;
  s.frame = frame;
  int level = pinned_level.load();
  const bool moving = state == SLATE_LISTEN || state == SLATE_RESPOND;
  s.level = level >= 0 ? (moving ? unsigned(level) : 0u) : display_audio_level();
  time_t now_s;
  s.clock = display_clock(now_s);
  if (s.clock) {
    struct tm local;
    localtime_r(&now_s, &local);
    static const char* const days[] = {"Sunday", "Monday", "Tuesday", "Wednesday",
                                       "Thursday", "Friday", "Saturday"};
    static const char* const months[] = {"January", "February", "March", "April",
                                         "May", "June", "July", "August",
                                         "September", "October", "November", "December"};
    int hour = local.tm_hour % 12 ? local.tm_hour % 12 : 12;
    std::snprintf(s.clock_text, sizeof(s.clock_text), "%d:%02d", hour, local.tm_min);
    std::snprintf(s.meridiem, sizeof(s.meridiem), "%s", local.tm_hour < 12 ? "AM" : "PM");
    std::snprintf(s.time, sizeof(s.time), "%s %s", s.clock_text, s.meridiem);
    std::snprintf(s.date, sizeof(s.date), "%s, %s %d", days[local.tm_wday % 7],
                  months[local.tm_mon % 12], local.tm_mday);
  }
  const uint64_t now = display_ms();
  s.hint = display_hint_shown(s.config, now);
  s.follow_remaining = display_follow_remaining(s.config, now);
  s.follow_total = s.config.follow_total_ms;
  s.timer_remaining = 0;
  if (extras.timer) {
    uint64_t elapsed = elapsed_s(now, extras.timer_ms);
    s.timer_remaining = extras.timer_card.remaining_s > elapsed
                            ? uint32_t(extras.timer_card.remaining_s - elapsed)
                            : 0;
  }
  s.timer = extras.timer && s.timer_remaining > 0;
  s.confirm_remaining = 0;
  if (extras.card.kind == CardKind::CONFIRM) {
    uint64_t elapsed = elapsed_s(now, extras.card_ms);
    uint32_t total = std::min<uint32_t>(extras.card.confirm.expires_in_s, 120);
    s.confirm_remaining = total > elapsed ? uint32_t(total - elapsed) : 0;
  }
  s.tasks = extras.tasks && elapsed_s(now, extras.tasks_ms) < extras.tasks_ttl_s ? extras.tasks : 0;
  const TurnOutcome outcome = s.config.outcome;
  const bool bad = outcome == TurnOutcome::UNSUCCESSFUL ||
                   outcome == TurnOutcome::UNABLE_TO_CONTINUE ||
                   outcome == TurnOutcome::INTERRUPTED;
  const bool note = s.config.text[0];
  const bool card =
      card_visible(extras, state, now, s.timer_remaining, s.confirm_remaining, s.timer, s.tasks);
  if (bad) s.content = Content::OUTCOME;
  else if (note && card) s.content = int(s.config.text_revision - extras.card_revision) > 0 ? Content::NOTE : Content::CARD;
  else if (note) s.content = Content::NOTE;
  else if (card) s.content = Content::CARD;
  else if (outcome == TurnOutcome::COMPLETED) s.content = Content::OUTCOME;
  else s.content = Content::NONE;
  s.pairing = display_pairing();
  s.eye_pin_since = pinned_eye_since.load();
  s.eye_pin_from = pinned_eye_from.load();
  s.expression = display_expression();
  s.glance = extras.glance && s.clock && state == IDLE && s.config.link == LinkStatus::ONLINE &&
             elapsed_s(now, extras.glance_ms) < extras.glance_ttl_s;
}

bool same(const Item& a, const Item& b) {
  return a.key == b.key && a.x == b.x && a.y == b.y && a.w == b.w && a.h == b.h;
}

void compose(uint16_t* pixels, const Frame& f, const Rect& area) {
  for (int y = area.y0; y < area.y1; ++y) std::fill(pixels + y * W + area.x0, pixels + y * W + area.x1, BG);
  for (unsigned i = 0; i < f.count; ++i) {
    const Item& item = f.items[i];
    if (intersect(area, bounds(item)).empty()) continue;
    switch (item.kind) {
      case Kind::FILL: {
        Rect r = intersect(area, bounds(item));
        for (int y = r.y0; y < r.y1; ++y) std::fill(pixels + y * W + r.x0, pixels + y * W + r.x1, item.color);
        break;
      }
      case Kind::RRECT: draw_rrect(pixels, item, area); break;
      case Kind::MASK:
        draw_mask(pixels, item.x, item.y, item.w, item.h, static_cast<const uint8_t*>(item.data), 4,
                  item.color, area);
        break;
      case Kind::TEXT: draw_text(pixels, item, area); break;
      case Kind::ORB: draw_orb(pixels, item, area); break;
      case Kind::ARC: draw_arc(pixels, item, area); break;
      case Kind::EYES: draw_eyes(pixels, item, area); break;
      case Kind::PLOT: draw_plot(pixels, item, area); break;
      case Kind::SHADE: draw_shade(pixels, item, area); break;
      case Kind::BITMAP: draw_bitmap(pixels, item, area); break;
    }
  }
}

Rect join(const Rect& a, const Rect& b) {
  return {std::min(a.x0, b.x0), std::min(a.y0, b.y0), std::max(a.x1, b.x1), std::max(a.y1, b.y1)};
}

int64_t area(const Rect& r) { return int64_t(r.x1 - r.x0) * (r.y1 - r.y0); }

bool touches(const Rect& a, const Rect& b) {
  if (!(a.x0 <= b.x1 && b.x0 <= a.x1 && a.y0 <= b.y1 && b.y0 <= a.y1)) return false;
  return area(join(a, b)) <= area(a) + area(b);
}

unsigned merge(Rect* rects, unsigned count) {
  bool merged = true;
  while (merged) {
    merged = false;
    for (unsigned i = 0; i < count && !merged; ++i) {
      for (unsigned j = i + 1; j < count; ++j) {
        if (!touches(rects[i], rects[j])) continue;
        rects[i] = join(rects[i], rects[j]);
        rects[j] = rects[--count];
        merged = true;
        break;
      }
    }
  }
  return count;
}

}

unsigned display_tft_overflows() { return overflows.load(); }
void display_pin_level(int level) { pinned_level.store(level); }

void display_pin_eyes(int since, int from) {
  pinned_eye_since.store(since);
  pinned_eye_from.store(from);
}

int display_expression_index(const char* name) {
  for (int i = 0; i < int(TFT_EXPRESSION_COUNT); ++i) {
    if (!std::strcmp(name, TFT_EXPRESSION_NAMES[i])) return i;
  }
  return -1;
}

unsigned display_tft_items() {
  Renderer& r = *renderer();
  return r.frames[r.current].count;
}

unsigned display_tft_texts(TftText* out, unsigned limit) {
  Renderer& r = *renderer();
  const Frame& f = r.frames[r.current];
  unsigned count = 0;
  for (unsigned i = 0; i < f.count && count < limit; ++i) {
    const Item& item = f.items[i];
    if (item.kind != Kind::TEXT) continue;
    TftText& text = out[count++];
    text.ink = {item.x, item.y, int16_t(item.x + item.w), int16_t(item.y + item.h)};
    text.framed = f.framed && item.x >= f.card.x0 && item.x < f.card.x1 && item.y >= f.card.y0 &&
                  item.y < f.card.y1;
    text.frame = {int16_t(f.card.x0), int16_t(f.card.y0), int16_t(f.card.x1), int16_t(f.card.y1)};
  }
  return count;
}

unsigned display_render(SlateState state, uint32_t frame, uint16_t* pixels, bool full,
                        DisplayRect* changed) {
  Renderer& r = *renderer();
  if (!r.extras_loaded || display_extras_revision() != r.extras_seen) {
    display_extras(r.extras, r.extras_seen);
    r.extras_loaded = true;
  }
  bitmap_hold(r.extras.card.kind == CardKind::IMAGE ? int(r.extras.card.image.slot) : -1);
  const unsigned next = r.drawn ? 1 - r.current : r.current;
  Frame& f = r.frames[next];
  f.count = 0;
  f.used = 0;
  f.overflow = false;
  f.framed = false;
  Scene scene{};
  make_scene(scene, state, frame, r.extras);
  scene.eyes = &r.eyes;
  Builder builder{f};
  Screen screen{builder, scene};
  screen.build();
  const bool overflow_started = f.overflow && !r.overflowing;
  r.overflowing = f.overflow;
  if (overflow_started) overflows.fetch_add(1);
  if (full || !r.drawn || overflow_started) {
    compose(pixels, f, {0, 0, W, H});
    r.current = next;
    r.drawn = true;
    changed[0] = {0, 0, uint16_t(W), uint16_t(H)};
    return 1;
  }
  const Frame& old = r.frames[r.current];
  unsigned dirty = 0;
  bool matched_old[MAX_ITEMS] = {};
  for (unsigned i = 0; i < f.count; ++i) {
    bool found = false;
    for (unsigned j = 0; j < old.count; ++j) {
      if (!matched_old[j] && same(f.items[i], old.items[j])) {
        matched_old[j] = true;
        found = true;
        break;
      }
    }
    if (!found && dirty < MAX_DIRTY) {
      Rect box = intersect(bounds(f.items[i]), {0, 0, W, H});
      if (!box.empty()) r.dirty[dirty++] = box;
    }
  }
  for (unsigned j = 0; j < old.count; ++j) {
    if (matched_old[j] || dirty >= MAX_DIRTY) continue;
    Rect box = intersect(bounds(old.items[j]), {0, 0, W, H});
    if (!box.empty()) r.dirty[dirty++] = box;
  }
  dirty = merge(r.dirty, dirty);
  if (dirty > DISPLAY_RECTS) {
    Rect all = r.dirty[0];
    for (unsigned i = 1; i < dirty; ++i) all = join(all, r.dirty[i]);
    r.dirty[0] = all;
    dirty = 1;
  }
  for (unsigned i = 0; i < dirty; ++i) {
    const Rect& box = r.dirty[i];
    compose(pixels, f, box);
    changed[i] = {uint16_t(box.x0), uint16_t(box.y0), uint16_t(box.x1 - box.x0),
                  uint16_t(box.y1 - box.y0)};
  }
  r.current = next;
  return dirty;
}
