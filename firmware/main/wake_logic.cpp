#include "wake_logic.h"
#include <math.h>
#include <stdio.h>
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

uint32_t wake_crc32(const uint8_t* data, size_t size, uint32_t seed) {
  uint32_t crc = ~seed;
  for (size_t i = 0; i < size; ++i) {
    crc ^= data[i];
    for (int bit = 0; bit < 8; ++bit) {
      uint32_t mask = -(crc & 1u);
      crc = (crc >> 1) ^ (0xEDB88320u & mask);
    }
  }
  return ~crc;
}

size_t wake_base64_encode(const uint8_t* data, size_t size, char* out, size_t capacity) {
  static constexpr char TABLE[] =
      "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  size_t needed = ((size + 2) / 3) * 4;
  if (!out || capacity < needed + 1) return 0;
  size_t pos = 0;
  for (size_t i = 0; i < size; i += 3) {
    uint32_t b0 = data[i];
    uint32_t b1 = (i + 1 < size) ? data[i + 1] : 0;
    uint32_t b2 = (i + 2 < size) ? data[i + 2] : 0;
    uint32_t triple = (b0 << 16) | (b1 << 8) | b2;
    out[pos++] = TABLE[(triple >> 18) & 0x3F];
    out[pos++] = TABLE[(triple >> 12) & 0x3F];
    out[pos++] = (i + 1 < size) ? TABLE[(triple >> 6) & 0x3F] : '=';
    out[pos++] = (i + 2 < size) ? TABLE[triple & 0x3F] : '=';
  }
  out[pos] = 0;
  return pos;
}

size_t wake_format_trace_hop(const WakeTraceHop& hop, char* out, size_t capacity) {
  if (!out || capacity < WAKE_TRACE_LINE_MAX) return 0;
  bool valid = (hop.flags & WAKE_TRACE_VALID) != 0;
  bool has_pcm = (hop.flags & WAKE_TRACE_PCM) != 0;
  if (valid && !hop.features) return 0;
  if (has_pcm && !hop.pcm) return 0;

  uint8_t header[12];
  header[0] = uint8_t(hop.epoch);
  header[1] = uint8_t(hop.epoch >> 8);
  header[2] = uint8_t(hop.epoch >> 16);
  header[3] = uint8_t(hop.epoch >> 24);
  header[4] = uint8_t(hop.seq);
  header[5] = uint8_t(hop.seq >> 8);
  header[6] = uint8_t(hop.seq >> 16);
  header[7] = uint8_t(hop.seq >> 24);
  header[8] = hop.flags;
  header[9] = hop.step;
  header[10] = hop.probability;
  header[11] = hop.average;

  uint32_t crc = wake_crc32(header, sizeof(header), 0);
  if (valid) {
    crc = wake_crc32(reinterpret_cast<const uint8_t*>(hop.features), WAKE_FEATURES, crc);
  }
  uint8_t pcm_le[WAKE_HOP_SAMPLES * 2];
  if (has_pcm) {
    for (size_t i = 0; i < WAKE_HOP_SAMPLES; ++i) {
      uint16_t word = uint16_t(hop.pcm[i]);
      pcm_le[2 * i] = uint8_t(word);
      pcm_le[2 * i + 1] = uint8_t(word >> 8);
    }
    crc = wake_crc32(pcm_le, sizeof(pcm_le), crc);
  }

  int head = snprintf(
      out, capacity,
      "slate.wake.trace: epoch=%lu seq=%lu flags=%u step=%u prob=%u avg=%u crc=%08lx feat=",
      static_cast<unsigned long>(hop.epoch), static_cast<unsigned long>(hop.seq),
      unsigned(hop.flags), unsigned(hop.step), unsigned(hop.probability), unsigned(hop.average),
      static_cast<unsigned long>(crc));
  if (head <= 0 || size_t(head) >= capacity) return 0;
  size_t pos = size_t(head);

  if (valid) {
    size_t n = wake_base64_encode(reinterpret_cast<const uint8_t*>(hop.features), WAKE_FEATURES,
                                  out + pos, capacity - pos);
    if (!n) return 0;
    pos += n;
  } else {
    if (pos + 2 >= capacity) return 0;
    out[pos++] = '-';
  }

  if (has_pcm) {
    if (pos + 6 >= capacity) return 0;
    memcpy(out + pos, " pcm=", 5);
    pos += 5;
    size_t n = wake_base64_encode(pcm_le, sizeof(pcm_le), out + pos, capacity - pos);
    if (!n) return 0;
    pos += n;
  }

  if (pos + 3 > capacity) return 0;
  out[pos++] = '\r';
  out[pos++] = '\n';
  out[pos] = 0;
  return pos;
}

bool wake_armed(const WakeGate& gate) {
  return gate.enabled && gate.state == IDLE && !gate.live && !gate.speaking;
}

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

void WakeDetector::clear_window() { disarm(false); }

void WakeDetector::disarm(bool speaking) {
  memset(recent_, 0, sizeof(recent_));
  index_ = 0;
  if (speaking) {
    int16_t guard = -int16_t(settings_.warmup < 25 ? settings_.warmup : 25);
    if (ignore_ > guard) ignore_ = guard;
  } else if (ignore_ < 0) {
    ++ignore_;
  }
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
