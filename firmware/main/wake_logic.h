#pragma once
#include <stddef.h>
#include <stdint.h>
#include "slate_state.h"

constexpr size_t WAKE_FEATURES = 40;
constexpr size_t WAKE_HOP_SAMPLES = 160;
constexpr size_t WAKE_MAX_WINDOW = 16;
constexpr size_t WAKE_PREROLL_HOPS = 40;

int8_t wake_quantize(uint16_t feature);
float wake_level_db(const int16_t* samples, size_t count);

struct WakeGate {
  bool turn_armed;
  bool speaking;
  bool live;
};

bool wake_armed(const WakeGate& gate);

struct WakeSettings {
  uint8_t cutoff;
  uint8_t window;
  uint8_t warmup;
};

class WakeDetector {
 public:
  explicit WakeDetector(WakeSettings settings);
  void reset();
  void clear_window();
  bool step(bool inferred, uint8_t probability);
  uint8_t average() const;

 private:
  WakeSettings settings_;
  uint8_t recent_[WAKE_MAX_WINDOW];
  uint8_t index_;
  int16_t ignore_;
};

enum class EndpointAction : uint8_t { WAIT, FINISH, ABANDON };

struct EndpointSettings {
  float margin_db;
  float floor_db;
  uint16_t grace_frames;
  uint16_t speech_frames;
  uint16_t silence_frames;
  uint16_t start_frames;
  uint16_t max_frames;
};

class NoiseFloor {
 public:
  NoiseFloor();
  void update(float level_db);
  float value() const;

 private:
  float value_;
  bool seeded_;
};

class Endpointer {
 public:
  explicit Endpointer(EndpointSettings settings);
  void start(float noise_db);
  EndpointAction step(float level_db);
  bool heard_speech() const;
  uint32_t frames() const;

 private:
  EndpointSettings settings_;
  float threshold_db_;
  uint32_t frames_;
  uint32_t speech_;
  uint32_t quiet_;
  bool active_;
};

enum class EnergyState : uint8_t { QUIET, WAKE, ACTIVE };

struct EnergyGateSettings {
  float margin_db;
  float floor_db;
  uint16_t hangover_frames;
  uint16_t warmup_frames;
};

class EnergyGate {
 public:
  explicit EnergyGate(EnergyGateSettings settings);
  void reset();
  EnergyState step(float level_db, float noise_db);

 private:
  EnergyGateSettings settings_;
  uint16_t warmup_;
  uint16_t hangover_;
  bool sleeping_;
};

constexpr WakeSettings WAKE_DEFAULTS = {242, 4, 100};
constexpr EndpointSettings ENDPOINT_DEFAULTS = {8.0f, -58.0f, 25, 25, 90, 600, 2000};
constexpr EnergyGateSettings ENERGY_GATE_DEFAULTS = {12.0f, -64.0f, 180, 150};
