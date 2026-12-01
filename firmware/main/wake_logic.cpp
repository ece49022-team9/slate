#include "wake_logic.h"
#include <math.h>
#include <string.h>

int8_t wake_quantize(uint16_t feature) {
  int32_t value = (int32_t(feature) * 256 + 333) / 666 - 128;
  if (value < -128) value = -128;
  if (value > 127) value = 127;
  return int8_t(value);
}

float wake_level_db(const int16_t* samples, size_t count) {
  if (!samples || !count) return -120.0f;
  double energy = 0;
  for (size_t i = 0; i < count; ++i) energy += double(samples[i]) * samples[i];
  double rms = sqrt(energy / count) / 32768.0;
  if (rms < 1e-6) return -120.0f;
  return float(20.0 * log10(rms));
}

bool wake_armed(const WakeGate& gate) { return gate.turn_armed && !gate.speaking && !gate.live; }

WakeDetector::WakeDetector(WakeSettings settings) : settings_(settings) {
  if (settings_.window < 1) settings_.window = 1;
  if (settings_.window > WAKE_MAX_WINDOW) settings_.window = WAKE_MAX_WINDOW;
  reset();
}

void WakeDetector::reset() {
  memset(recent_, 0, sizeof(recent_));
  index_ = 0;
  ignore_ = -int16_t(settings_.warmup);
}

bool WakeDetector::step(bool inferred, uint8_t probability) {
  if (inferred) {
    index_ = uint8_t((index_ + 1) % settings_.window);
    recent_[index_] = probability;
  }
  if (recent_[index_] < settings_.cutoff && ignore_ < 0) ++ignore_;
  if (ignore_ < 0) return false;
  uint32_t sum = 0;
  for (uint8_t i = 0; i < settings_.window; ++i) sum += recent_[i];
  if (sum <= uint32_t(settings_.cutoff) * settings_.window) return false;
  reset();
  return true;
}

void WakeDetector::clear_window() {
  memset(recent_, 0, sizeof(recent_));
  index_ = 0;
  if (ignore_ < 0) ++ignore_;
}

uint8_t WakeDetector::average() const {
  uint32_t sum = 0;
  for (uint8_t i = 0; i < settings_.window; ++i) sum += recent_[i];
  return uint8_t(sum / settings_.window);
}

NoiseFloor::NoiseFloor() : value_(-70.0f), seeded_(false) {}

void NoiseFloor::update(float level_db) {
  if (!isfinite(level_db)) return;
  if (level_db < -100.0f) level_db = -100.0f;
  if (!seeded_) {
    value_ = level_db;
    seeded_ = true;
  } else if (level_db < value_) {
    value_ += 0.2f * (level_db - value_);
  } else {
    value_ += 0.002f * (level_db - value_);
  }
}

float NoiseFloor::value() const { return value_; }

Endpointer::Endpointer(EndpointSettings settings)
    : settings_(settings), threshold_db_(settings.floor_db), frames_(0), speech_(0), quiet_(0),
      active_(false) {}

void Endpointer::start(float noise_db) {
  float relative = noise_db + settings_.margin_db;
  threshold_db_ = relative > settings_.floor_db ? relative : settings_.floor_db;
  frames_ = 0;
  speech_ = 0;
  quiet_ = 0;
  active_ = true;
}

EndpointAction Endpointer::step(float level_db) {
  if (!active_) return EndpointAction::WAIT;
  ++frames_;
  if (frames_ > settings_.grace_frames) {
    if (level_db >= threshold_db_) {
      ++speech_;
      quiet_ = 0;
    } else {
      ++quiet_;
    }
  }
  EndpointAction action = EndpointAction::WAIT;
  if (speech_ >= settings_.speech_frames && quiet_ >= settings_.silence_frames) {
    action = EndpointAction::FINISH;
  } else if (speech_ < settings_.speech_frames && frames_ >= settings_.start_frames) {
    action = EndpointAction::ABANDON;
  } else if (frames_ >= settings_.max_frames) {
    action = EndpointAction::FINISH;
  }
  if (action != EndpointAction::WAIT) active_ = false;
  return action;
}

bool Endpointer::heard_speech() const { return speech_ >= settings_.speech_frames; }

uint32_t Endpointer::frames() const { return frames_; }

EnergyGate::EnergyGate(EnergyGateSettings settings) : settings_(settings) { reset(); }

void EnergyGate::reset() {
  warmup_ = settings_.warmup_frames;
  hangover_ = 0;
  sleeping_ = false;
}

EnergyState EnergyGate::step(float level_db, float noise_db) {
  float relative = noise_db + settings_.margin_db;
  float threshold = relative > settings_.floor_db ? relative : settings_.floor_db;
  bool loud = level_db >= threshold;
  if (warmup_ > 0) {
    --warmup_;
    if (loud) hangover_ = settings_.hangover_frames;
    else if (hangover_ > 0) --hangover_;
    sleeping_ = false;
    return EnergyState::ACTIVE;
  }
  if (loud) {
    bool waking = sleeping_;
    sleeping_ = false;
    hangover_ = settings_.hangover_frames;
    return waking ? EnergyState::WAKE : EnergyState::ACTIVE;
  }
  if (hangover_ > 0) {
    --hangover_;
    sleeping_ = false;
    return EnergyState::ACTIVE;
  }
  sleeping_ = true;
  return EnergyState::QUIET;
}
