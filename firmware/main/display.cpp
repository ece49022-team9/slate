#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <mutex>
#ifndef SLATE_TFT
#include <glcdfont.c>
#endif
#include "freertos/FreeRTOS.h"
#include "display.h"
#include "display_card.h"
#include "display_tft.h"
#if __has_include("esp_timer.h")
#include "esp_timer.h"
#endif

static std::atomic<SlateState> current_state{SLATE_ERROR};
static std::atomic<unsigned> revision{0};
static std::atomic<unsigned> audio_level{0};
static std::atomic<unsigned> speaker_level{0};
static std::atomic<uint32_t> device_status{0xff03};
static std::atomic<int64_t> pinned_clock{-1};
static std::atomic<int32_t> pairing_code{-1};
static std::atomic<int64_t> pinned_ms{-1};
static std::atomic<int> pinned_link{-1};
static std::atomic<int64_t> pinned_device{-1};
static portMUX_TYPE config_lock = portMUX_INITIALIZER_UNLOCKED;
static constexpr DisplayConfig resting{false, 0xffffff, 27.0f, "", 0, LinkStatus::NO_WIFI,
                                       TurnOutcome::NONE, false, false, false, 0,
                                       DisplayHint::NONE,
                                       0, 0, 0};
static constexpr uint32_t FOLLOW_GUARD_MS = 300;
static constexpr uint32_t HINT_MS = 2000;
static constexpr uint16_t FOLLOW_565 = 0x8dbf;
static DisplayConfig config = resting;

static void forget_turn();

static void reset_turn_look() {
  config.custom = resting.custom;
  config.color = resting.color;
  config.radius = resting.radius;
  config.text[0] = 0;
  config.outcome = TurnOutcome::NONE;
}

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

void display_set_text(const char* text) {
  portENTER_CRITICAL(&config_lock);
  std::strncpy(config.text, text, sizeof(config.text) - 1);
  config.text[sizeof(config.text) - 1] = 0;
  config.text_revision = revision.fetch_add(1) + 1;
  portEXIT_CRITICAL(&config_lock);
}

void display_set_link(LinkStatus link) {
  portENTER_CRITICAL(&config_lock);
  if (config.link != link) {
    config.link = link;
    revision.fetch_add(1);
  }
  portEXIT_CRITICAL(&config_lock);
}

void display_set_outcome(TurnOutcome outcome) {
  portENTER_CRITICAL(&config_lock);
  const bool keep = config.outcome == TurnOutcome::INTERRUPTED && outcome != TurnOutcome::NONE &&
                    outcome != TurnOutcome::INTERRUPTED;
  if (!keep) {
    config.outcome = outcome;
    revision.fetch_add(1);
  }
  portEXIT_CRITICAL(&config_lock);
}

void display_set_mic_live(bool live) {
  portENTER_CRITICAL(&config_lock);
  if (config.mic_live != live) {
    config.mic_live = live;
    revision.fetch_add(1);
  }
  portEXIT_CRITICAL(&config_lock);
}

void display_set_approval(bool pending) {
  portENTER_CRITICAL(&config_lock);
  if (config.approval != pending) {
    config.approval = pending;
    revision.fetch_add(1);
  }
  portEXIT_CRITICAL(&config_lock);
}

void display_set_approval_voice(bool listening) {
  portENTER_CRITICAL(&config_lock);
  if (config.approval_voice != listening) {
    config.approval_voice = listening;
    revision.fetch_add(1);
  }
  portEXIT_CRITICAL(&config_lock);
}

void display_set_follow(uint32_t window_ms) {
  const uint64_t now = display_ms();
  portENTER_CRITICAL(&config_lock);
  config.follow_ms = now;
  config.follow_total_ms = FOLLOW_GUARD_MS + window_ms;
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
}

void display_set_hint(DisplayHint hint) {
  const uint64_t now = display_ms();
  portENTER_CRITICAL(&config_lock);
  config.hint = hint;
  config.hint_ms = now;
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
}

uint32_t display_follow_remaining(const DisplayConfig& settings, uint64_t now) {
  const uint64_t elapsed = now > settings.follow_ms ? now - settings.follow_ms : 0;
  return settings.follow_total_ms > elapsed ? uint32_t(settings.follow_total_ms - elapsed) : 0;
}

DisplayHint display_hint_shown(const DisplayConfig& settings, uint64_t now) {
  if (settings.hint == DisplayHint::NONE || now < settings.hint_ms) return DisplayHint::NONE;
  return now - settings.hint_ms < HINT_MS ? settings.hint : DisplayHint::NONE;
}

void display_clear() {
  portENTER_CRITICAL(&config_lock);
  reset_turn_look();
  revision.fetch_add(1);
  portEXIT_CRITICAL(&config_lock);
  forget_turn();
}

void display_snapshot(DisplayConfig& value) {
  portENTER_CRITICAL(&config_lock);
  value = config;
  value.revision = revision.load();
  portEXIT_CRITICAL(&config_lock);
  int link = pinned_link.load();
  if (link >= 0) value.link = LinkStatus(link);
}

void display_pin_link(int link) { pinned_link.store(link); }

void display_set_state(SlateState state) {
  if (current_state.load() == state) return;
  audio_level.store(0);
  speaker_level.store(0);
  portENTER_CRITICAL(&config_lock);
  config.hint = DisplayHint::NONE;
  if (state != SLATE_FOLLOW) config.follow_total_ms = 0;
  if (state == SLATE_LISTEN) reset_turn_look();
  portEXIT_CRITICAL(&config_lock);
  if (state == SLATE_LISTEN) forget_turn();
  current_state.store(state);
  revision.fetch_add(1);
}

DisplayStatus display_status(SlateState state, const DisplayConfig& settings) {
  constexpr uint16_t RED = 0xf800, GREEN = 0x07e0, AMBER = 0xfd20, YELLOW = 0xffe0;
  constexpr uint16_t SKY = 0x5d1f, MAGENTA = 0xf81f, WHITE = 0xffff, GREY = 0x8410;
  constexpr uint16_t CYAN = 0x07ff;
  DisplayStatus status{{"", 0}, {"", 0}, settings.mic_live};
  const DisplayHint hint = display_hint_shown(settings, display_ms());
  if (settings.link == LinkStatus::NO_WIFI) status.link = {"Wi-Fi offline", RED};
  else if (settings.link == LinkStatus::NO_CLOUD) status.link = {"Cloud offline", RED};
  else if (settings.mic_live) status.link = {"Mic live", CYAN};
  if (hint == DisplayHint::HOLD_TO_TALK) {
    status.label = {"Hold to talk", WHITE};
  } else if (hint == DisplayHint::DOUBLE_TO_UNMUTE) {
    status.label = {"Double press: unmute", WHITE};
  } else if (hint == DisplayHint::OFFLINE) {
    status.label = {"No connection", RED};
  } else if (hint == DisplayHint::POWER_OFF) {
    status.label = {"Release to stay on", AMBER};
  } else if (hint == DisplayHint::NOT_APPROVED) {
    status.label = {"Not approved", WHITE};
  } else if (hint == DisplayHint::RELEASE_TO_APPROVE) {
    status.label = {"Release to approve", AMBER};
  } else if (hint == DisplayHint::SETUP) {
    status.label = {"Keep holding: setup", AMBER};
  } else if (state == SLATE_MUTE) {
    status.label = {"Mic muted", WHITE};
  } else if (settings.approval) {
    status.label = {"Hold to approve", AMBER};
  } else if (settings.outcome == TurnOutcome::COMPLETED) {
    status.label = {"Completed", GREEN};
  } else if (settings.outcome == TurnOutcome::UNSUCCESSFUL) {
    status.label = {"Unsuccessful", RED};
  } else if (settings.outcome == TurnOutcome::UNABLE_TO_CONTINUE) {
    status.label = {"Unable to continue", AMBER};
  } else if (settings.outcome == TurnOutcome::INTERRUPTED) {
    status.label = {"Interrupted", AMBER};
  } else if (state == SLATE_LISTEN) {
    status.label = {"Listening", GREEN};
  } else if (state == SLATE_TRANSCRIBE) {
    status.label = {"Processing", SKY};
  } else if (state == SLATE_RESPOND) {
    status.label = {"Responding", YELLOW};
  } else if (state == SLATE_ERROR) {
    status.label = {"Error", MAGENTA};
  } else if (state == SLATE_FOLLOW) {
    status.label = {"Go ahead", FOLLOW_565};
  } else if (state == IDLE && settings.link == LinkStatus::ONLINE) {
    status.label = {"Ready", GREY};
  }
  return status;
}

SlateState display_get_state() { return current_state.load(); }
unsigned display_revision() { return revision.load(); }

static void smooth(std::atomic<unsigned>& level, float rms) {
  unsigned target = rms > 60.0f ? std::min(1000u, unsigned((rms - 60.0f) * 5.0f)) : 0;
  unsigned previous = level.load();
  level.store(target > previous ? (3 * target + previous) / 4 : (target + 7 * previous) / 8);
}

void display_submit_audio(float rms) { smooth(audio_level, rms); }
void display_submit_speaker(float rms) { smooth(speaker_level, rms); }

unsigned display_audio_level() {
  SlateState state = current_state.load();
  if (state == SLATE_LISTEN) return audio_level.load();
  if (state == SLATE_RESPOND) return speaker_level.load();
  return 0;
}



static uint32_t pack_device(DisplayDevice device) {
  return uint32_t(uint8_t(device.wifi_bars)) | (uint32_t(uint8_t(device.battery_percent)) << 8) |
         (uint32_t(device.charging) << 16);
}

void display_set_device(DisplayDevice device) { device_status.store(pack_device(device)); }

void display_pin_device(bool pinned, DisplayDevice device) {
  pinned_device.store(pinned ? int64_t(pack_device(device)) : -1);
}

DisplayDevice display_device() {
  int64_t pinned = pinned_device.load();
  uint32_t packed = pinned >= 0 ? uint32_t(pinned) : device_status.load();
  return {int8_t(packed & 0xff), int8_t((packed >> 8) & 0xff), bool((packed >> 16) & 1)};
}

void display_set_pairing(int32_t passkey) {
  pairing_code.store(passkey >= 0 && passkey < 1000000 ? passkey : -1);
  revision.fetch_add(1);
}

int32_t display_pairing() { return pairing_code.load(); }

static std::atomic<int> expression_override{-1};

void display_set_expression(int index) {
  expression_override.store(index);
  revision.fetch_add(1);
}

int display_expression() { return expression_override.load(); }

void display_pin_clock(int64_t epoch) { pinned_clock.store(epoch); }

bool display_clock(time_t& now) {
  int64_t pinned = pinned_clock.load();
  if (pinned >= 0) {
    now = time_t(pinned);
    return true;
  }
  if (pinned < -1) return false;
  now = time(nullptr);
  return now > 1700000000;
}

namespace {
struct Board {
  std::mutex writer;
  DisplayExtras master;
  DisplayExtras slots[2];
  std::atomic<unsigned> sequence[2];
  std::atomic<unsigned> active;
  std::atomic<unsigned> revision;
};
}

static Board* board() {
  static Board* shared = [] {
    void* memory = std::calloc(1, sizeof(Board));
    return new (memory) Board();
  }();
  return shared;
}

template <typename Change>
static void publish(Change change) {
  Board& b = *board();
  std::lock_guard<std::mutex> hold(b.writer);
  change(b.master);
  unsigned slot = 1 - b.active.load(std::memory_order_relaxed);
  b.sequence[slot].fetch_add(1, std::memory_order_acq_rel);
  std::atomic_thread_fence(std::memory_order_release);
  std::memcpy(&b.slots[slot], &b.master, sizeof(DisplayExtras));
  std::atomic_thread_fence(std::memory_order_release);
  b.sequence[slot].fetch_add(1, std::memory_order_release);
  b.active.store(slot, std::memory_order_release);
  b.revision.fetch_add(1, std::memory_order_release);
  revision.fetch_add(1);
}

unsigned display_extras_revision() { return board()->revision.load(std::memory_order_acquire); }

void display_extras(DisplayExtras& out, unsigned& seen) {
  Board& b = *board();
  for (;;) {
    unsigned version = b.revision.load(std::memory_order_acquire);
    unsigned slot = b.active.load(std::memory_order_acquire);
    unsigned before = b.sequence[slot].load(std::memory_order_acquire);
    if (before & 1) continue;
    std::memcpy(&out, &b.slots[slot], sizeof(DisplayExtras));
    std::atomic_thread_fence(std::memory_order_acquire);
    if (b.sequence[slot].load(std::memory_order_relaxed) != before) continue;
    seen = version;
    return;
  }
}

static void copy_text(char* target, size_t size, const char* text) {
  std::strncpy(target, text, size - 1);
  target[size - 1] = 0;
}

static void forget_turn() {
#ifdef SLATE_TFT
  publish([](DisplayExtras& e) {
    e.live[0] = 0;
    e.asked[0] = 0;
    e.outcome = DisplayOutcomeText{};
    if (!(e.card.kind == CardKind::TIMER && e.timer)) e.card.kind = CardKind::NONE;
  });
#endif
}

void display_set_live(const char* text) {
  publish([&](DisplayExtras& e) { copy_text(e.live, sizeof(e.live), text); });
}

void display_set_asked(const char* text) {
  publish([&](DisplayExtras& e) { copy_text(e.asked, sizeof(e.asked), text); });
}

void display_set_outcome_text(const DisplayOutcomeText& text) {
  publish([&](DisplayExtras& e) { e.outcome = text; });
}

uint64_t display_ms() {
  int64_t pinned = pinned_ms.load();
  if (pinned >= 0) return uint64_t(pinned);
#if __has_include("esp_timer.h")
  return uint64_t(esp_timer_get_time() / 1000);
#else
  return 0;
#endif
}

void display_pin_ms(int64_t ms) { pinned_ms.store(ms); }

static bool all_done(const CardTask& task) {
  for (unsigned i = 0; i < task.count; ++i) {
    if (task.steps[i].state != StepState::DONE) return false;
  }
  return task.count > 0;
}

void display_set_card(const DisplayCard& card) {
  const uint64_t now_ms = display_ms();
  publish([&](DisplayExtras& e) {
    if (card.kind == CardKind::TIMER) {
      e.timer = true;
      e.timer_card = card.timer;
      e.timer_ms = now_ms;
    }
    if (card.kind == CardKind::TASK) {
      e.tasks = all_done(card.task) ? 0 : std::max<uint8_t>(e.tasks, 1);
      e.tasks_ms = now_ms;
      e.tasks_ttl_s = card.ttl_s ? card.ttl_s : 600;
    }
    e.card = card;
    e.card_ms = now_ms;
    e.card_revision = revision.load() + 1;
  });
}

void display_clear_card() {
  publish([&](DisplayExtras& e) { e.card.kind = CardKind::NONE; });
}

void display_cancel_timer() {
  publish([&](DisplayExtras& e) {
    e.timer = false;
    if (e.card.kind == CardKind::TIMER) e.card.kind = CardKind::NONE;
  });
}

void display_set_tasks(uint8_t count) {
  const uint64_t now_ms = display_ms();
  publish([&](DisplayExtras& e) {
    e.tasks = count;
    e.tasks_ms = now_ms;
    e.tasks_ttl_s = 600;
  });
}

void display_set_background(uint8_t running) { display_set_tasks(running); }

void display_set_glance(const DisplayGlance& glance, uint32_t ttl_s) {
  const uint64_t now_ms = display_ms();
  publish([&](DisplayExtras& e) {
    e.glance = true;
    e.glance_card = glance;
    e.glance_ms = now_ms;
    e.glance_ttl_s = ttl_s;
  });
}

#ifndef SLATE_TFT
namespace {
struct Layout {
  unsigned center_x;
  unsigned center_y;
  unsigned text_center_y;
  unsigned orb_half;
  unsigned text_orb_half;
  float orb_scale;
  unsigned text_top;
  unsigned text_rows;
  unsigned columns;
  unsigned lines;
  unsigned glyph;
  unsigned bottom;
  unsigned band_rows;
  unsigned band_tops[2];
  unsigned band_glyph;
  bool incremental;
};
#ifdef SLATE_TFT
constexpr Layout layout{159, 119, 108, DISPLAY_ORB_SPAN / 2, 69, 1.3f, 184, 56, 26, 3, 2, 4,
                        40, {4, 22}, 2, true};
#else
constexpr Layout layout{63, 63, 63, DISPLAY_ORB_SPAN / 2, DISPLAY_ORB_SPAN / 2, 1.0f, 96, 32,
                        21, 4, 1, 0, 18, {1, 10}, 1, false};
#endif
static_assert(layout.columns * layout.lines >= sizeof(DisplayConfig::text) - 1);
static_assert(layout.lines * 8 * layout.glyph + layout.bottom <= layout.text_rows);
static_assert(2 * (layout.center_x + 1) == DISPLAY_WIDTH);
static_assert(2 * (layout.center_y + 1) == DISPLAY_HEIGHT);
static_assert(layout.center_y + 1 >= layout.orb_half);
static_assert(layout.text_center_y + 1 >= layout.text_orb_half);
static_assert(layout.text_orb_half <= layout.orb_half);
static_assert(layout.center_y + layout.orb_half < DISPLAY_HEIGHT);
static_assert(layout.text_top + layout.text_rows <= DISPLAY_HEIGHT);
static_assert(layout.columns * 6 * layout.glyph <= DISPLAY_WIDTH);
static_assert(!layout.incremental ||
              layout.text_center_y + layout.text_orb_half < layout.text_top);
static_assert(!layout.incremental || layout.center_y + 1 - layout.orb_half >= layout.band_rows);
static_assert(!layout.incremental ||
              layout.text_center_y + 1 - layout.text_orb_half >= layout.band_rows);
static_assert(layout.incremental || layout.text_center_y == layout.center_y);
static_assert(layout.center_x + layout.orb_half < DISPLAY_WIDTH);
static_assert(layout.band_tops[1] + 8 * layout.band_glyph <= layout.band_rows);
static_assert(layout.band_tops[0] + 8 * layout.band_glyph <= layout.band_tops[1]);
static_assert(20 * 6 * layout.band_glyph <= DISPLAY_WIDTH);
static_assert(layout.band_rows <= layout.text_top);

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

static void draw_glyphs(uint16_t* pixels, unsigned x, unsigned y, const char* text,
                        unsigned length, unsigned glyph, uint16_t color) {
  for (unsigned i = 0; i < length; ++i) {
    for (unsigned column = 0; column < 5; ++column) {
      uint8_t bits = font[uint8_t(text[i]) * 5 + column];
      for (unsigned row = 0; row < 8; ++row) {
        if (!(bits & (1 << row))) continue;
        for (unsigned dy = 0; dy < glyph; ++dy) {
          uint16_t* start =
              pixels + (y + row * glyph + dy) * DISPLAY_WIDTH + x + i * 6 * glyph + column * glyph;
          std::fill_n(start, glyph, color);
        }
      }
    }
  }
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
    draw_glyphs(pixels, left, top + line * cell_height, text + starts[line], lengths[line],
                layout.glyph, 0xffff);
  }
}

static void draw_band(uint16_t* pixels, const DisplayStatus& status) {
  std::fill_n(pixels, layout.band_rows * DISPLAY_WIDTH, uint16_t{0});
  const DisplayLine lines[] = {status.link, status.label};
  for (unsigned i = 0; i < 2; ++i) {
    unsigned length = std::strlen(lines[i].text);
    if (!length) continue;
    unsigned width = length * 6 * layout.band_glyph - layout.band_glyph;
    draw_glyphs(pixels, (DISPLAY_WIDTH - width) / 2, layout.band_tops[i], lines[i].text, length,
                layout.band_glyph, lines[i].color);
  }
}

static void draw_follow_bar(uint16_t* pixels, const DisplayConfig& settings) {
  const uint32_t remaining = display_follow_remaining(settings, display_ms());
  if (!remaining || !settings.follow_total_ms) return;
  const unsigned span = DISPLAY_WIDTH - 8;
  const unsigned width = unsigned(uint64_t(span) * remaining / settings.follow_total_ms);
  const unsigned left = (DISPLAY_WIDTH - width) / 2;
  for (unsigned row = layout.band_rows; row < layout.band_rows + 2; ++row) {
    std::fill_n(pixels + row * DISPLAY_WIDTH + left, width, FOLLOW_565);
  }
}

static bool same_status(const DisplayStatus& a, const DisplayStatus& b) {
  return a.link.color == b.link.color && a.label.color == b.label.color &&
         !std::strcmp(a.link.text, b.link.text) && !std::strcmp(a.label.text, b.label.text);
}

unsigned display_render(SlateState state, uint32_t frame, uint16_t* pixels, bool full,
                        DisplayRect* changed) {
  static unsigned drawn_half = 0;
  static unsigned drawn_center = layout.center_y;
  static char drawn_text[sizeof(DisplayConfig::text)] = "";
  static DisplayStatus drawn_status{{"", 0}, {"", 0}, false};
  constexpr uint16_t colors[] = {0xffff, 0x07e0, 0x0000, 0x001f, 0xffe0, 0xf81f, FOLLOW_565};
  static_assert(sizeof(colors) / sizeof(colors[0]) == SLATE_FOLLOW + 1);
  DisplayConfig settings;
  display_snapshot(settings);
  const DisplayStatus status = display_status(state, settings);
  const bool lit = static_cast<unsigned>(state) <= SLATE_FOLLOW && state != SLATE_MUTE;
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
  const unsigned limit = text[0] ? layout.text_orb_half : layout.orb_half;
  const bool moved = !full && center_y != drawn_center;
  unsigned half = layout.orb_half;
  Box area = orb_box(center_y, half);
  if (full) std::fill_n(pixels, DISPLAY_PIXELS, uint16_t{0});
  if (layout.incremental) {
    unsigned needed = 0;
    if (lit) {
      needed = std::min(limit, unsigned(std::ceil((radius + 12.0f) * layout.orb_scale)) + 1);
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
  const bool band_changed = full || !same_status(status, drawn_status);
  unsigned count = 0;
  if (layout.incremental && text_changed) draw_text(pixels, text);
  if (half) draw_orb(pixels, center_y, half, lit, color, radius);
  if (!layout.incremental || band_changed) draw_band(pixels, status);
  if (!layout.incremental && text_changed) draw_text(pixels, text);
  if (state == SLATE_FOLLOW) draw_follow_bar(pixels, settings);
  if (layout.incremental && text_changed) area.bottom = std::min(area.bottom, layout.text_top);
  if (area.left < area.right && area.top < area.bottom) {
    changed[count++] = {uint16_t(area.left), uint16_t(area.top), uint16_t(area.right - area.left),
                        uint16_t(area.bottom - area.top)};
  }
  if (text_changed) {
    changed[count++] = {0, uint16_t(layout.text_top), uint16_t(DISPLAY_WIDTH),
                        uint16_t(layout.text_rows)};
  }
  if (band_changed) {
    changed[count++] = {0, 0, uint16_t(DISPLAY_WIDTH), uint16_t(layout.band_rows)};
  }
  std::strcpy(drawn_text, text);
  drawn_center = center_y;
  drawn_status = status;
  if (!full) return count;
  changed[0] = {0, 0, uint16_t(DISPLAY_WIDTH), uint16_t(DISPLAY_HEIGHT)};
  return 1;
}
#endif
