#pragma once
#include <stdint.h>
#include <time.h>
#include "slate_state.h"

#ifdef SLATE_TFT
constexpr unsigned DISPLAY_WIDTH = 240;
constexpr unsigned DISPLAY_HEIGHT = 320;
constexpr unsigned DISPLAY_ORB_SPAN = 154;
constexpr unsigned DISPLAY_RECTS = 8;
#else
constexpr unsigned DISPLAY_WIDTH = 128;
constexpr unsigned DISPLAY_HEIGHT = 128;
constexpr unsigned DISPLAY_ORB_SPAN = 128;
constexpr unsigned DISPLAY_RECTS = 3;
#endif
constexpr unsigned DISPLAY_PIXELS = DISPLAY_WIDTH * DISPLAY_HEIGHT;
constexpr unsigned DISPLAY_ORB_PIXELS = DISPLAY_ORB_SPAN * DISPLAY_ORB_SPAN;

enum class LinkStatus : uint8_t { ONLINE, NO_WIFI, NO_CLOUD };
enum class TurnOutcome : uint8_t { NONE, COMPLETED, UNSUCCESSFUL, UNABLE_TO_CONTINUE, INTERRUPTED };
enum class DisplayHint : uint8_t { NONE, HOLD_TO_TALK, DOUBLE_TO_UNMUTE, OFFLINE, POWER_OFF, NOT_APPROVED, RELEASE_TO_APPROVE, SETUP };

struct DisplayConfig {
  bool custom;
  uint32_t color;
  float radius;
  char text[65];
  unsigned revision;
  LinkStatus link;
  TurnOutcome outcome;
  bool mic_live;
  bool approval;
  bool approval_voice;
  unsigned text_revision;
  DisplayHint hint;
  uint64_t hint_ms;
  uint64_t follow_ms;
  uint32_t follow_total_ms;
};

struct DisplayLine {
  const char* text;
  uint16_t color;
};

struct DisplayStatus {
  DisplayLine link;
  DisplayLine label;
  bool mic_live;
};

struct DisplayRect {
  uint16_t x;
  uint16_t y;
  uint16_t width;
  uint16_t height;
};

struct DisplayDevice {
  int8_t wifi_bars;
  int8_t battery_percent;
  bool charging;
};

void display_set_state(SlateState state);
SlateState display_get_state();
unsigned display_revision();
void display_submit_audio(float rms);
void display_submit_speaker(float rms);
unsigned display_audio_level();
bool display_set_orb(uint32_t color, float radius);
void display_set_text(const char* text);
void display_set_link(LinkStatus link);
void display_set_outcome(TurnOutcome outcome);
void display_set_mic_live(bool live);
void display_set_approval(bool pending);
void display_set_approval_voice(bool listening);
void display_clear();
void display_set_follow(uint32_t window_ms);
void display_set_hint(DisplayHint hint);
void display_set_background(uint8_t running);
void display_snapshot(DisplayConfig& config);
DisplayStatus display_status(SlateState state, const DisplayConfig& config);
void display_set_device(DisplayDevice device);
void display_set_pairing(int32_t passkey);
void display_set_expression(int index);
int display_expression();
int32_t display_pairing();
DisplayDevice display_device();
void display_pin_clock(int64_t epoch);
void display_pin_link(int link);
void display_pin_device(bool pinned, DisplayDevice device);
bool display_clock(time_t& now);
unsigned display_render(SlateState state, uint32_t frame, uint16_t* pixels, bool full,
                        DisplayRect* changed);
