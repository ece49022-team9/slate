#include "turn_machine.h"
#include <algorithm>
#include <math.h>

static const char* STATE_NAMES[] = {"IDLE",  "LISTENING", "MUTED",    "THINKING", "SPEAKING",
                                    "ERROR", "FOLLOW_UP", "APPROVAL", "LIVE"};
static const char* EVENT_NAMES[] = {
    "WAKE",       "PRESS",           "HOLD",          "RELEASE",       "DOUBLE",
    "REPLY_AUDIO", "REPLY_DONE",     "APPROVAL_OPENED", "APPROVAL_CLOSED", "CANCELLED",
    "FAILED",     "LINK_DOWN",       "LINK_UP",       "LIVE_STARTED",  "LIVE_ENDED",
    "HINT_DONE",  "HINT_PENDING",    "EXPECTS_REPLY", "REMOTE_MUTE",   "DOWN",
    "ANNOUNCEMENT", "ANSWER_EXPECTED"};

float turn_level_db(const int16_t* samples, size_t count) {
  if (!samples || !count) return -120.0f;
  double energy = 0;
  for (size_t i = 0; i < count; ++i) energy += double(samples[i]) * samples[i];
  double rms = sqrt(energy / double(count)) / 32768.0;
  if (rms < 1e-6) return -120.0f;
  return float(20.0 * log10(rms));
}

const char* turn_state_name(TurnState state) {
  return state < TurnState::COUNT ? STATE_NAMES[uint8_t(state)] : "?";
}

const char* turn_event_name(TurnEvent event) {
  return event < TurnEvent::COUNT ? EVENT_NAMES[uint8_t(event)] : "?";
}

TurnMachine::TurnMachine(TurnSettings settings)
    : settings_(settings),
      state_(TurnState::IDLE),
      origin_(TurnOrigin::NONE),
      hint_(EndHint::NONE),
      muted_(false),
      online_(true),
      approval_(false),
      heard_(false),
      expects_reply_(false),
      announcement_(false),
      held_(false),
      ready_(false),
      answer_expected_(false),
      answer_window_(false),
      has_user_level_(false),
      now_ms_(0),
      quiet_until_ms_(0),
      held_since_ms_(0),
      burst_ms_(0),
      entered_ms_(0),
      deadline_(0),
      has_deadline_(false),
      speech_run_ms_(0),
      quiet_ms_(0),
      onset_run_ms_(0),
      last_audio_ms_(0),
      floor_(settings.floor_seed_db),
      user_level_(0.0f),
      levels_{},
      level_count_(TURN_FLOOR_FRAMES),
      level_next_(0) {
  std::fill(levels_, levels_ + TURN_FLOOR_FRAMES, settings.floor_seed_db);
}

bool TurnMachine::wake_armed() const {
  if (muted_ || int32_t(now_ms_ - quiet_until_ms_) < 0) return false;
  switch (state_) {
    case TurnState::IDLE:
    case TurnState::FOLLOW_UP:
    case TurnState::THINKING:
    case TurnState::APPROVAL:
    case TurnState::ERROR:
      return true;
    default:
      return false;
  }
}

bool TurnMachine::hearing_locally() const {
  return state_ == TurnState::FOLLOW_UP || (state_ == TurnState::APPROVAL && answer_window_);
}

bool TurnMachine::uploading() const {
  return state_ == TurnState::LISTENING || state_ == TurnState::LIVE;
}

uint32_t TurnMachine::silence_needed_ms() const {
  if (held_) return settings_.held_silence_ms;
  switch (hint_) {
    case EndHint::DONE:
      return settings_.fast_silence_ms;
    case EndHint::PENDING:
      return settings_.slow_silence_ms;
    default:
      return settings_.base_silence_ms;
  }
}

void TurnMachine::seed_floor(float floor_db) {
  if (!isfinite(floor_db)) return;
  floor_ = floor_db;
  std::fill(levels_, levels_ + TURN_FLOOR_FRAMES, floor_db);
  level_next_ = 0;
}

TurnState TurnMachine::resting() const {
  if (muted_) return TurnState::MUTED;
  if (approval_) return TurnState::APPROVAL;
  return TurnState::IDLE;
}

bool TurnMachine::due(uint32_t now_ms) const {
  return has_deadline_ && int32_t(now_ms - deadline_) >= 0;
}

float TurnMachine::threshold(float margin) const {
  float relative = floor_ + margin;
  return relative > settings_.floor_db ? relative : settings_.floor_db;
}

float TurnMachine::onset_threshold() const {
  float onset = threshold(settings_.onset_margin_db);
  if (onset < settings_.onset_floor_db) onset = settings_.onset_floor_db;
  if (has_user_level_) {
    float near = user_level_ - settings_.onset_below_user_db;
    if (onset < near) onset = near;
  }
  return onset;
}

void TurnMachine::track_floor(float level_db) {
  if (level_db < -100.0f) level_db = -100.0f;
  levels_[level_next_] = level_db;
  level_next_ = (level_next_ + 1) % TURN_FLOOR_FRAMES;
  float sorted[TURN_FLOOR_FRAMES];
  std::copy(levels_, levels_ + level_count_, sorted);
  std::sort(sorted, sorted + level_count_);
  floor_ = sorted[level_count_ / 10];
}

TurnOutput TurnMachine::stay(uint16_t actions) const { return {state_, state_, actions, origin_}; }

TurnOutput TurnMachine::go(TurnState to, uint16_t actions, uint32_t now_ms) {
  TurnState from = state_;
  state_ = to;
  entered_ms_ = now_ms;
  has_deadline_ = false;
  onset_run_ms_ = 0;
  burst_ms_ = 0;
  held_ = false;
  ready_ = false;
  answer_window_ = false;
  if (to != TurnState::SPEAKING) answer_expected_ = false;
  switch (to) {
    case TurnState::FOLLOW_UP:
      deadline_ = now_ms + settings_.guard_ms +
                  (expects_reply_ ? settings_.question_follow_ms : settings_.follow_ms);
      has_deadline_ = true;
      break;
    case TurnState::ERROR:
      deadline_ = now_ms + settings_.error_ms;
      has_deadline_ = true;
      break;
    case TurnState::THINKING:
      deadline_ = now_ms + settings_.thinking_ms;
      has_deadline_ = true;
      break;
    case TurnState::SPEAKING:
      last_audio_ms_ = now_ms;
      break;
    case TurnState::LIVE:
      quiet_ms_ = 0;
      deadline_ = now_ms + settings_.live_max_ms;
      has_deadline_ = true;
      break;
    case TurnState::IDLE:
    case TurnState::MUTED:
    case TurnState::APPROVAL:
      origin_ = TurnOrigin::NONE;
      announcement_ = false;
      heard_ = false;
      break;
    default:
      break;
  }
  return {from, to, actions, origin_};
}

TurnOutput TurnMachine::rest(uint16_t actions, uint32_t now_ms) {
  return go(resting(), actions, now_ms);
}

TurnOutput TurnMachine::open_turn(TurnOrigin origin, uint16_t actions, uint32_t now_ms) {
  heard_ = false;
  if (!online_) return go(TurnState::ERROR, actions | ACT_OFFLINE, now_ms);
  origin_ = origin;
  hint_ = EndHint::NONE;
  heard_ = origin == TurnOrigin::FOLLOW_UP || origin == TurnOrigin::APPROVAL;
  speech_run_ms_ = heard_ ? settings_.speech_ms : 0;
  quiet_ms_ = 0;
  expects_reply_ = false;
  announcement_ = false;
  if (origin != TurnOrigin::APPROVAL) approval_ = false;
  return go(TurnState::LISTENING, actions | ACT_OPEN_TURN, now_ms);
}

TurnOutput TurnMachine::event(TurnEvent event, uint32_t now_ms) {
  now_ms_ = now_ms;
  switch (event) {
    case TurnEvent::WAKE:
      if (!wake_armed()) return stay();
      return open_turn(TurnOrigin::WAKE,
                       state_ == TurnState::FOLLOW_UP ? ACT_SEND_PREROLL : ACT_NONE, now_ms);

    case TurnEvent::DOWN:
      if (state_ == TurnState::SPEAKING) return stay(ACT_STOP_SPEECH);
      return stay();

    case TurnEvent::PRESS:
      switch (state_) {
        case TurnState::IDLE:
        case TurnState::MUTED:
          return stay(ACT_HINT);
        case TurnState::ERROR:
        case TurnState::FOLLOW_UP:
          return rest(ACT_NONE, now_ms);
        case TurnState::LISTENING:
        case TurnState::THINKING:
          return rest(ACT_CANCEL_TURN, now_ms);
        case TurnState::SPEAKING:
          return rest(ACT_STOP_SPEECH, now_ms);
        case TurnState::APPROVAL:
          approval_ = false;
          return rest(ACT_DECLINE, now_ms);
        case TurnState::LIVE:
          return rest(ACT_HANG_UP, now_ms);
        default:
          return stay();
      }

    case TurnEvent::HOLD: {
      if (muted_ && !settings_.muted_hold_turn) return stay(ACT_HINT);
      TurnOutput out = stay();
      switch (state_) {
        case TurnState::IDLE:
        case TurnState::ERROR:
        case TurnState::MUTED:
        case TurnState::THINKING:
          out = open_turn(TurnOrigin::BUTTON, ACT_NONE, now_ms);
          break;
        case TurnState::FOLLOW_UP:
          out = open_turn(TurnOrigin::BUTTON, ACT_SEND_PREROLL, now_ms);
          break;
        case TurnState::SPEAKING:
          out = open_turn(TurnOrigin::BUTTON, ACT_STOP_SPEECH, now_ms);
          break;
        case TurnState::LIVE:
          return rest(ACT_HANG_UP, now_ms);
        default:
          break;
      }
      if (state_ == TurnState::LISTENING || state_ == TurnState::APPROVAL) {
        held_ = true;
        held_since_ms_ = now_ms;
      }
      return out;
    }

    case TurnEvent::RELEASE: {
      if (!held_) return stay();
      held_ = false;
      if (state_ == TurnState::LISTENING) {
        if (heard_) return go(TurnState::THINKING, ACT_END_TURN | ACT_RELEASE_TAIL, now_ms);
        return rest(ACT_CANCEL_TURN, now_ms);
      }
      if (state_ == TurnState::APPROVAL) {
        int32_t held_for = int32_t(now_ms - held_since_ms_);
        if (held_for < int32_t(settings_.approve_hold_ms)) {
          approval_ = false;
          return rest(ACT_DECLINE, now_ms);
        }
        if (held_for <= int32_t(settings_.approve_longest_ms)) {
          approval_ = false;
          return rest(ACT_APPROVE, now_ms);
        }
      }
      return stay();
    }

    case TurnEvent::DOUBLE: {
      uint16_t actions = ACT_NONE;
      if (state_ == TurnState::LISTENING || state_ == TurnState::THINKING) actions |= ACT_CANCEL_TURN;
      if (state_ == TurnState::SPEAKING) actions |= ACT_STOP_SPEECH;
      if (state_ == TurnState::LIVE) actions |= ACT_HANG_UP;
      muted_ = !muted_;
      return rest(actions | (muted_ ? ACT_MUTE : ACT_UNMUTE), now_ms);
    }

    case TurnEvent::REPLY_AUDIO:
      if (state_ == TurnState::THINKING) {
        last_audio_ms_ = now_ms;
        return go(TurnState::SPEAKING, ACT_NONE, now_ms);
      }
      if (state_ == TurnState::SPEAKING) last_audio_ms_ = now_ms;
      return stay();

    case TurnEvent::ANNOUNCEMENT:
      switch (state_) {
        case TurnState::IDLE:
        case TurnState::MUTED:
        case TurnState::APPROVAL:
        case TurnState::FOLLOW_UP:
        case TurnState::ERROR:
          origin_ = TurnOrigin::NONE;
          announcement_ = true;
          return go(TurnState::SPEAKING, ACT_NONE, now_ms);
        case TurnState::SPEAKING:
          last_audio_ms_ = now_ms;
          return stay();
        default:
          return stay();
      }

    case TurnEvent::REPLY_DONE:
      if (state_ != TurnState::SPEAKING && state_ != TurnState::THINKING) return stay();
      quiet_until_ms_ = now_ms + settings_.guard_ms + SPEAKER_DRAIN_MS;
      if (approval_ && !muted_) {
        bool answer = answer_expected_ && online_ &&
                      (!has_user_level_ || user_level_ - floor_ >= settings_.follow_snr_db);
        TurnOutput out = go(TurnState::APPROVAL, ACT_NONE, now_ms);
        if (answer) {
          answer_window_ = true;
          deadline_ = now_ms + settings_.guard_ms + settings_.answer_ms;
          has_deadline_ = true;
        }
        return out;
      }
      if (!announcement_ && !muted_ && online_ && origin_ != TurnOrigin::NONE &&
          has_user_level_ && user_level_ - floor_ >= settings_.follow_snr_db) {
        return go(TurnState::FOLLOW_UP, ACT_NONE, now_ms);
      }
      return rest(ACT_NONE, now_ms);

    case TurnEvent::APPROVAL_OPENED:
      approval_ = true;
      if (state_ == TurnState::IDLE || state_ == TurnState::FOLLOW_UP) {
        return go(TurnState::APPROVAL, ACT_NONE, now_ms);
      }
      return stay();

    case TurnEvent::APPROVAL_CLOSED:
      approval_ = false;
      if (state_ == TurnState::APPROVAL) return rest(ACT_NONE, now_ms);
      return stay();

    case TurnEvent::CANCELLED:
      switch (state_) {
        case TurnState::LISTENING:
        case TurnState::THINKING:
        case TurnState::SPEAKING:
          return rest(ACT_NONE, now_ms);
        default:
          return stay();
      }

    case TurnEvent::FAILED:
      switch (state_) {
        case TurnState::MUTED:
        case TurnState::ERROR:
          return stay();
        default:
          return go(TurnState::ERROR, ACT_NONE, now_ms);
      }

    case TurnEvent::LINK_DOWN:
      online_ = false;
      switch (state_) {
        case TurnState::LISTENING:
        case TurnState::THINKING:
        case TurnState::SPEAKING:
        case TurnState::FOLLOW_UP:
        case TurnState::LIVE:
          return go(TurnState::ERROR, ACT_OFFLINE, now_ms);
        default:
          return stay();
      }

    case TurnEvent::LINK_UP:
      online_ = true;
      return stay();

    case TurnEvent::LIVE_STARTED:
      if (muted_ || !online_ || state_ == TurnState::LIVE) return stay();
      return go(TurnState::LIVE, state_ == TurnState::SPEAKING ? ACT_STOP_SPEECH : ACT_NONE, now_ms);

    case TurnEvent::LIVE_ENDED:
      if (state_ == TurnState::LIVE) return rest(ACT_NONE, now_ms);
      if (state_ == TurnState::LISTENING) return rest(ACT_CANCEL_TURN, now_ms);
      return stay();

    case TurnEvent::HINT_DONE:
    case TurnEvent::HINT_PENDING:
      if (state_ != TurnState::LISTENING) return stay();
      hint_ = event == TurnEvent::HINT_DONE ? EndHint::DONE : EndHint::PENDING;
      if (heard_ && quiet_ms_ >= silence_needed_ms()) {
        return go(TurnState::THINKING, ACT_END_TURN, now_ms);
      }
      return stay();

    case TurnEvent::EXPECTS_REPLY:
      expects_reply_ = true;
      return stay();

    case TurnEvent::ANSWER_EXPECTED:
      if (approval_ && (state_ == TurnState::SPEAKING || state_ == TurnState::THINKING)) {
        answer_expected_ = true;
      }
      return stay();

    case TurnEvent::REMOTE_MUTE:
      if (muted_) return stay();
      muted_ = true;
      switch (state_) {
        case TurnState::SPEAKING:
        case TurnState::THINKING:
          return stay(ACT_MUTE);
        case TurnState::LISTENING:
          return rest(ACT_MUTE | ACT_CANCEL_TURN, now_ms);
        case TurnState::LIVE:
          return rest(ACT_MUTE | ACT_HANG_UP, now_ms);
        default:
          return rest(ACT_MUTE, now_ms);
      }

    default:
      return stay();
  }
}

TurnOutput TurnMachine::audio(float level_db, uint32_t now_ms) {
  now_ms_ = now_ms;
  if (!isfinite(level_db)) return stay();
  if (state_ == TurnState::LISTENING) {
    bool loud = level_db >= threshold(settings_.margin_db);
    if (loud) {
      burst_ms_ += settings_.frame_ms;
      speech_run_ms_ += settings_.frame_ms;
      if (burst_ms_ >= settings_.burst_ms) quiet_ms_ = 0;
      if (speech_run_ms_ >= settings_.speech_ms) heard_ = true;
      if (hint_ == EndHint::DONE && burst_ms_ >= settings_.speech_ms) hint_ = EndHint::NONE;
      if (!has_user_level_) {
        user_level_ = level_db;
        has_user_level_ = true;
      } else {
        user_level_ += 0.1f * (level_db - user_level_);
      }
    } else {
      burst_ms_ = 0;
      quiet_ms_ += settings_.frame_ms;
    }
    track_floor(level_db);
    if (heard_ && quiet_ms_ >= silence_needed_ms()) {
      return go(TurnState::THINKING, ACT_END_TURN, now_ms);
    }
    return stay();
  }
  if (state_ == TurnState::LIVE) {
    if (level_db >= threshold(settings_.margin_db)) {
      quiet_ms_ = 0;
    } else {
      quiet_ms_ += settings_.frame_ms;
    }
    track_floor(level_db);
    if (quiet_ms_ >= settings_.live_quiet_ms) return rest(ACT_HANG_UP, now_ms);
    return stay();
  }
  if (state_ == TurnState::FOLLOW_UP || (state_ == TurnState::APPROVAL && answer_window_)) {
    if (int32_t(now_ms - entered_ms_) < int32_t(settings_.guard_ms)) return stay();
    if (held_) return stay();
    if (level_db >= onset_threshold()) {
      onset_run_ms_ += settings_.frame_ms;
      if (onset_run_ms_ >= settings_.onset_ms) {
        TurnOrigin origin =
            state_ == TurnState::APPROVAL ? TurnOrigin::APPROVAL : TurnOrigin::FOLLOW_UP;
        return open_turn(origin, ACT_SEND_PREROLL, now_ms);
      }
    } else {
      onset_run_ms_ = onset_run_ms_ > settings_.frame_ms ? onset_run_ms_ - settings_.frame_ms : 0;
    }
    track_floor(level_db);
  }
  return stay();
}

TurnOutput TurnMachine::tick(uint32_t now_ms) {
  now_ms_ = now_ms;
  int32_t elapsed = int32_t(now_ms - entered_ms_);
  switch (state_) {
    case TurnState::LISTENING:
      if (!held_ && !heard_ && elapsed >= int32_t(settings_.no_speech_ms)) {
        return rest(ACT_CANCEL_TURN, now_ms);
      }
      if (elapsed >= int32_t(held_ ? settings_.held_max_ms : settings_.max_turn_ms)) {
        return heard_ ? go(TurnState::THINKING, ACT_END_TURN, now_ms)
                      : rest(ACT_CANCEL_TURN, now_ms);
      }
      return stay();
    case TurnState::THINKING:
      if (due(now_ms)) return go(TurnState::ERROR, ACT_CANCEL_TURN, now_ms);
      return stay();
    case TurnState::SPEAKING:
      if (int32_t(now_ms - last_audio_ms_) >= int32_t(settings_.speaking_quiet_ms)) {
        return rest(ACT_STOP_SPEECH, now_ms);
      }
      return stay();
    case TurnState::FOLLOW_UP:
    case TurnState::ERROR:
      if (due(now_ms)) return rest(ACT_NONE, now_ms);
      return stay();
    case TurnState::LIVE:
      if (due(now_ms)) return rest(ACT_HANG_UP, now_ms);
      return stay();
    case TurnState::APPROVAL:
      if (answer_window_ && due(now_ms)) {
        answer_window_ = false;
        has_deadline_ = false;
      }
      if (held_ && !ready_ &&
          int32_t(now_ms - held_since_ms_) >= int32_t(settings_.approve_hold_ms)) {
        ready_ = true;
        return stay(ACT_APPROVE_READY);
      }
      return stay();
    default:
      return stay();
  }
}

TurnOutput TurnMachine::force(TurnState state, uint32_t now_ms) {
  now_ms_ = now_ms;
  switch (state) {
    case TurnState::MUTED:
      muted_ = true;
      return go(TurnState::MUTED, ACT_MUTE | (uploading() ? ACT_CANCEL_TURN : ACT_NONE), now_ms);
    case TurnState::IDLE: {
      uint16_t actions = muted_ ? ACT_UNMUTE : ACT_NONE;
      if (state_ == TurnState::LISTENING || state_ == TurnState::THINKING) actions |= ACT_CANCEL_TURN;
      if (state_ == TurnState::SPEAKING) actions |= ACT_STOP_SPEECH;
      if (state_ == TurnState::LIVE) actions |= ACT_HANG_UP;
      muted_ = false;
      approval_ = false;
      return go(TurnState::IDLE, actions, now_ms);
    }
    case TurnState::LISTENING:
      if (state_ == TurnState::LISTENING) return stay();
      muted_ = false;
      return open_turn(TurnOrigin::BUTTON,
                       state_ == TurnState::SPEAKING ? ACT_STOP_SPEECH : ACT_NONE, now_ms);
    case TurnState::THINKING:
      if (state_ == TurnState::LISTENING) return go(TurnState::THINKING, ACT_END_TURN, now_ms);
      return go(TurnState::THINKING, ACT_NONE, now_ms);
    case TurnState::SPEAKING:
    case TurnState::ERROR:
    case TurnState::FOLLOW_UP:
      return go(state, ACT_NONE, now_ms);
    default:
      return stay();
  }
}

ButtonGesture::ButtonGesture(uint16_t debounce_ms, uint16_t hold_ms, uint16_t double_ms)
    : debounce_ms_(debounce_ms),
      hold_ms_(hold_ms),
      double_ms_(double_ms),
      raw_(false),
      stable_(false),
      armed_(false),
      started_(false),
      holding_(false),
      quick_pending_(false),
      doubling_(false),
      swallow_(false),
      changed_ms_(0),
      down_ms_(0),
      quick_ms_(0) {}

uint32_t ButtonGesture::held_ms(uint32_t now_ms) const {
  return stable_ && armed_ ? now_ms - down_ms_ : 0;
}

bool ButtonGesture::step(bool pressed, uint32_t now_ms, TurnEvent& event) {
  if (!started_) {
    started_ = true;
    raw_ = stable_ = pressed;
    armed_ = !pressed;
    changed_ms_ = now_ms;
    return false;
  }
  if (pressed != raw_) {
    raw_ = pressed;
    changed_ms_ = now_ms;
  }
  if (quick_pending_ && int32_t(now_ms - quick_ms_) > int32_t(double_ms_)) quick_pending_ = false;
  if (int32_t(now_ms - changed_ms_) >= int32_t(debounce_ms_) && raw_ != stable_) {
    stable_ = raw_;
    if (!armed_) {
      if (!stable_) armed_ = true;
      return false;
    }
    if (stable_) {
      down_ms_ = now_ms;
      holding_ = false;
      swallow_ = false;
      doubling_ = quick_pending_;
      quick_pending_ = false;
      event = TurnEvent::DOWN;
      return true;
    }
    if (holding_) {
      holding_ = false;
      if (swallow_) {
        swallow_ = false;
        return false;
      }
      event = TurnEvent::RELEASE;
      return true;
    }
    if (doubling_) {
      doubling_ = false;
      event = TurnEvent::DOUBLE;
      return true;
    }
    quick_pending_ = true;
    quick_ms_ = now_ms;
    event = TurnEvent::PRESS;
    return true;
  }
  if (armed_ && stable_ && !holding_ && int32_t(now_ms - down_ms_) >= int32_t(hold_ms_)) {
    holding_ = true;
    if (doubling_) {
      doubling_ = false;
      swallow_ = true;
      event = TurnEvent::DOUBLE;
      return true;
    }
    event = TurnEvent::HOLD;
    return true;
  }
  return false;
}
