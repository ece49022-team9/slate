#pragma once
#include <stddef.h>
#include <stdint.h>

enum class TurnState : uint8_t {
  IDLE,
  LISTENING,
  MUTED,
  THINKING,
  SPEAKING,
  ERROR,
  FOLLOW_UP,
  APPROVAL,
  LIVE,
  COUNT
};

enum class TurnEvent : uint8_t {
  WAKE,
  PRESS,
  HOLD,
  RELEASE,
  DOUBLE,
  REPLY_AUDIO,
  REPLY_DONE,
  APPROVAL_OPENED,
  APPROVAL_CLOSED,
  CANCELLED,
  FAILED,
  LINK_DOWN,
  LINK_UP,
  LIVE_STARTED,
  LIVE_ENDED,
  HINT_DONE,
  HINT_PENDING,
  EXPECTS_REPLY,
  REMOTE_MUTE,
  DOWN,
  ANNOUNCEMENT,
  ANSWER_EXPECTED,
  COUNT
};

enum class TurnOrigin : uint8_t { NONE, WAKE, BUTTON, FOLLOW_UP, APPROVAL };

enum class EndHint : uint8_t { NONE, DONE, PENDING };

constexpr bool MUTED_HOLD_OPENS_ONE_TURN = true;
constexpr uint16_t BUTTON_DEBOUNCE_MS = 30;
constexpr uint16_t BUTTON_HOLD_MS = 300;
constexpr uint16_t BUTTON_DOUBLE_MS = 400;
constexpr uint16_t APPROVE_HOLD_MS = 1000;
constexpr uint16_t APPROVE_LONGEST_MS = 3000;
constexpr uint16_t SETUP_HOLD_MS = 5000;
constexpr uint16_t POWER_COUNTDOWN_MS = 4000;
constexpr uint16_t POWER_OFF_HOLD_MS = 6000;
constexpr uint16_t SPEAKER_DRAIN_MS = 60;
constexpr size_t TURN_FLOOR_FRAMES = 150;

enum TurnAction : uint16_t {
  ACT_NONE = 0,
  ACT_OPEN_TURN = 1 << 0,
  ACT_END_TURN = 1 << 1,
  ACT_CANCEL_TURN = 1 << 2,
  ACT_STOP_SPEECH = 1 << 3,
  ACT_APPROVE = 1 << 4,
  ACT_DECLINE = 1 << 5,
  ACT_HANG_UP = 1 << 6,
  ACT_SEND_PREROLL = 1 << 7,
  ACT_MUTE = 1 << 8,
  ACT_UNMUTE = 1 << 9,
  ACT_OFFLINE = 1 << 10,
  ACT_HINT = 1 << 11,
  ACT_RELEASE_TAIL = 1 << 12,
  ACT_APPROVE_READY = 1 << 13
};

struct TurnSettings {
  uint16_t frame_ms;
  float margin_db;
  float onset_margin_db;
  float onset_floor_db;
  float onset_below_user_db;
  float follow_snr_db;
  float floor_db;
  float floor_seed_db;
  uint16_t speech_ms;
  uint16_t burst_ms;
  uint16_t onset_ms;
  uint16_t fast_silence_ms;
  uint16_t base_silence_ms;
  uint16_t slow_silence_ms;
  uint16_t held_silence_ms;
  uint16_t no_speech_ms;
  uint16_t max_turn_ms;
  uint16_t held_max_ms;
  uint16_t approve_hold_ms;
  uint16_t approve_longest_ms;
  uint16_t follow_ms;
  uint16_t question_follow_ms;
  uint16_t answer_ms;
  uint16_t guard_ms;
  uint16_t error_ms;
  uint32_t thinking_ms;
  uint32_t speaking_quiet_ms;
  uint32_t live_quiet_ms;
  uint32_t live_max_ms;
  bool muted_hold_turn;
};

constexpr TurnSettings TURN_DEFAULTS = {20,
                                        8.0f,
                                        8.0f,
                                        -42.0f,
                                        8.0f,
                                        6.0f,
                                        -58.0f,
                                        -60.0f,
                                        120,
                                        40,
                                        160,
                                        300,
                                        800,
                                        2000,
                                        4000,
                                        5000,
                                        30000,
                                        60000,
                                        APPROVE_HOLD_MS,
                                        APPROVE_LONGEST_MS,
                                        5000,
                                        8000,
                                        8000,
                                        300,
                                        1500,
                                        130000,
                                        120000,
                                        60000,
                                        1800000,
                                        MUTED_HOLD_OPENS_ONE_TURN};

struct TurnOutput {
  TurnState from;
  TurnState to;
  uint16_t actions;
  TurnOrigin origin;
  bool changed() const { return from != to; }
};

float turn_level_db(const int16_t* samples, size_t count);
const char* turn_state_name(TurnState state);
const char* turn_event_name(TurnEvent event);

class TurnMachine {
 public:
  explicit TurnMachine(TurnSettings settings = TURN_DEFAULTS);
  TurnOutput event(TurnEvent event, uint32_t now_ms);
  TurnOutput audio(float level_db, uint32_t now_ms);
  TurnOutput tick(uint32_t now_ms);
  TurnOutput force(TurnState state, uint32_t now_ms);
  void seed_floor(float floor_db);

  TurnState state() const { return state_; }
  TurnOrigin origin() const { return origin_; }
  EndHint hint() const { return hint_; }
  bool muted() const { return muted_; }
  bool online() const { return online_; }
  bool approval_pending() const { return approval_; }
  bool heard_speech() const { return heard_; }
  bool held() const { return held_; }
  bool answer_window() const { return answer_window_; }
  bool hearing_locally() const;
  float floor_db() const { return floor_; }
  bool wake_armed() const;
  bool uploading() const;
  uint32_t window_ends_ms() const { return deadline_; }
  uint32_t held_since_ms() const { return held_since_ms_; }
  uint32_t silence_needed_ms() const;

 private:
  TurnOutput go(TurnState to, uint16_t actions, uint32_t now_ms);
  TurnOutput stay(uint16_t actions = ACT_NONE) const;
  TurnOutput open_turn(TurnOrigin origin, uint16_t actions, uint32_t now_ms);
  TurnOutput rest(uint16_t actions, uint32_t now_ms);
  TurnState resting() const;
  bool due(uint32_t now_ms) const;
  float threshold(float margin) const;
  float onset_threshold() const;
  void track_floor(float level_db);

  TurnSettings settings_;
  TurnState state_;
  TurnOrigin origin_;
  EndHint hint_;
  bool muted_;
  bool online_;
  bool approval_;
  bool heard_;
  bool expects_reply_;
  bool announcement_;
  bool held_;
  bool ready_;
  bool answer_expected_;
  bool answer_window_;
  bool has_user_level_;
  uint32_t now_ms_;
  uint32_t quiet_until_ms_;
  uint32_t held_since_ms_;
  uint32_t burst_ms_;
  uint32_t entered_ms_;
  uint32_t deadline_;
  bool has_deadline_;
  uint32_t speech_run_ms_;
  uint32_t quiet_ms_;
  uint32_t onset_run_ms_;
  uint32_t last_audio_ms_;
  float floor_;
  float user_level_;
  float levels_[TURN_FLOOR_FRAMES];
  size_t level_count_;
  size_t level_next_;
};

class ButtonGesture {
 public:
  ButtonGesture(uint16_t debounce_ms = BUTTON_DEBOUNCE_MS, uint16_t hold_ms = BUTTON_HOLD_MS,
                uint16_t double_ms = BUTTON_DOUBLE_MS);
  bool step(bool pressed, uint32_t now_ms, TurnEvent& event);
  bool down() const { return stable_ && armed_; }
  uint32_t held_ms(uint32_t now_ms) const;

 private:
  uint16_t debounce_ms_;
  uint16_t hold_ms_;
  uint16_t double_ms_;
  bool raw_;
  bool stable_;
  bool armed_;
  bool started_;
  bool holding_;
  bool quick_pending_;
  bool doubling_;
  bool swallow_;
  uint32_t changed_ms_;
  uint32_t down_ms_;
  uint32_t quick_ms_;
};
