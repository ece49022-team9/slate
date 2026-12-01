#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <vector>
#include "frontend.h"
#include "frontend_util.h"
#include "wake_logic.h"

static void detector() {
  unsigned cutoff, window, warmup, count;
  if (scanf("%u %u %u %u", &cutoff, &window, &warmup, &count) != 4) exit(2);
  WakeDetector detector({uint8_t(cutoff), uint8_t(window), uint8_t(warmup)});
  for (unsigned i = 0; i < count; ++i) {
    unsigned inferred, probability;
    if (scanf("%u %u", &inferred, &probability) != 2) exit(2);
    if (inferred == 2) {
      detector.clear_window();
      printf("0 %u\n", unsigned(detector.average()));
      continue;
    }
    bool heard = detector.step(inferred != 0, uint8_t(probability));
    printf("%d %u\n", heard ? 1 : 0, unsigned(detector.average()));
  }
}

static void trace_hop() {
  unsigned long epoch, seq;
  unsigned flags, step, prob, avg;
  if (scanf("%lu %lu %u %u %u %u", &epoch, &seq, &flags, &step, &prob, &avg) != 6) exit(2);
  int8_t feat[WAKE_FEATURES] = {};
  if (flags & WAKE_TRACE_VALID) {
    for (size_t i = 0; i < WAKE_FEATURES; ++i) {
      int v;
      if (scanf("%d", &v) != 1) exit(2);
      feat[i] = int8_t(v);
    }
  }
  int16_t pcm[WAKE_HOP_SAMPLES] = {};
  if (flags & WAKE_TRACE_PCM) {
    for (size_t i = 0; i < WAKE_HOP_SAMPLES; ++i) {
      int v;
      if (scanf("%d", &v) != 1) exit(2);
      pcm[i] = int16_t(v);
    }
  }
  WakeTraceHop hop = {
      uint32_t(epoch),
      uint32_t(seq),
      uint8_t(flags),
      uint8_t(step),
      uint8_t(prob),
      uint8_t(avg),
      (flags & WAKE_TRACE_VALID) ? feat : nullptr,
      (flags & WAKE_TRACE_PCM) ? pcm : nullptr,
  };
  char line[WAKE_TRACE_LINE_MAX];
  size_t len = wake_format_trace_hop(hop, line, sizeof(line));
  if (!len) exit(3);
  fwrite(line, 1, len, stdout);
}

static void endpoint() {
  EndpointSettings settings;
  float noise;
  unsigned grace, speech, silence, start, most, count;
  if (scanf("%f %f %u %u %u %u %u %f %u", &settings.margin_db, &settings.floor_db, &grace, &speech,
            &silence, &start, &most, &noise, &count) != 9) {
    exit(2);
  }
  settings.grace_frames = uint16_t(grace);
  settings.speech_frames = uint16_t(speech);
  settings.silence_frames = uint16_t(silence);
  settings.start_frames = uint16_t(start);
  settings.max_frames = uint16_t(most);
  Endpointer endpointer(settings);
  endpointer.start(noise);
  for (unsigned i = 0; i < count; ++i) {
    float level;
    if (scanf("%f", &level) != 1) exit(2);
    printf("%d\n", int(endpointer.step(level)));
  }
}

static void floor_track() {
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  NoiseFloor floor;
  for (unsigned i = 0; i < count; ++i) {
    float level;
    if (scanf("%f", &level) != 1) exit(2);
    floor.update(level);
    printf("%.4f\n", floor.value());
  }
}

static void quantize() {
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  for (unsigned i = 0; i < count; ++i) {
    unsigned feature;
    if (scanf("%u", &feature) != 1) exit(2);
    printf("%d\n", int(wake_quantize(uint16_t(feature))));
  }
}

static void gate() {
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  for (unsigned i = 0; i < count; ++i) {
    unsigned enabled, state, live, speaking;
    if (scanf("%u %u %u %u", &enabled, &state, &live, &speaking) != 4) exit(2);
    WakeGate gate = {enabled != 0, SlateState(state), live != 0, speaking != 0};
    printf("%d\n", wake_armed(gate) ? 1 : 0);
  }
}

static void energy() {
  EnergyGateSettings settings;
  unsigned hangover, warmup, count;
  if (scanf("%f %f %u %u %u", &settings.margin_db, &settings.floor_db, &hangover, &warmup,
            &count) != 5) {
    exit(2);
  }
  settings.hangover_frames = uint16_t(hangover);
  settings.warmup_frames = uint16_t(warmup);
  EnergyGate gate(settings);
  for (unsigned i = 0; i < count; ++i) {
    float level, noise;
    if (scanf("%f %f", &level, &noise) != 2) exit(2);
    printf("%d\n", int(gate.step(level, noise)));
  }
}

static void level() {
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  std::vector<int16_t> samples(count);
  for (unsigned i = 0; i < count; ++i) {
    int sample;
    if (scanf("%d", &sample) != 1) exit(2);
    samples[i] = int16_t(sample);
  }
  printf("%.4f\n", wake_level_db(samples.data(), samples.size()));
}

static void features() {
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  std::vector<int16_t> samples(count);
  for (unsigned i = 0; i < count; ++i) {
    int sample;
    if (scanf("%d", &sample) != 1) exit(2);
    samples[i] = int16_t(sample);
  }
  FrontendConfig config = {};
  config.window.size_ms = 30;
  config.window.step_size_ms = 10;
  config.filterbank.num_channels = WAKE_FEATURES;
  config.filterbank.lower_band_limit = 125.0f;
  config.filterbank.upper_band_limit = 7500.0f;
  config.noise_reduction.smoothing_bits = 10;
  config.noise_reduction.even_smoothing = 0.025f;
  config.noise_reduction.odd_smoothing = 0.06f;
  config.noise_reduction.min_signal_remaining = 0.05f;
  config.pcan_gain_control.enable_pcan = 1;
  config.pcan_gain_control.strength = 0.95f;
  config.pcan_gain_control.offset = 80.0f;
  config.pcan_gain_control.gain_bits = 21;
  config.log_scale.enable_log = 1;
  config.log_scale.scale_shift = 6;
  FrontendState state;
  if (!FrontendPopulateState(&config, &state, 16000)) exit(3);
  for (size_t at = 0; at + WAKE_HOP_SAMPLES <= samples.size(); at += WAKE_HOP_SAMPLES) {
    size_t used = 0;
    FrontendOutput output = FrontendProcessSamples(&state, samples.data() + at, WAKE_HOP_SAMPLES, &used);
    if (!output.size) continue;
    for (size_t i = 0; i < output.size; ++i) printf(i ? " %u" : "%u", unsigned(output.values[i]));
    printf("\n");
  }
  FrontendFreeStateContents(&state);
}

int main() {
  char command[32];
  while (scanf("%31s", command) == 1) {
    std::string name = command;
    if (name == "detector") detector();
    else if (name == "endpoint") endpoint();
    else if (name == "floor") floor_track();
    else if (name == "quantize") quantize();
    else if (name == "gate") gate();
    else if (name == "energy") energy();
    else if (name == "level") level();
    else if (name == "features") features();
    else if (name == "trace_hop") trace_hop();
    else return 2;
    printf("end\n");
    fflush(stdout);
  }
  return 0;
}
