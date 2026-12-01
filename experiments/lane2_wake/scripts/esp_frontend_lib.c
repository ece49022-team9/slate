#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include "frontend.h"
#include "frontend_util.h"

int extract_esp_features(const int16_t* pcm, int num_samples, int step_ms, uint16_t* out, int max_frames) {
  if (!pcm || !out || num_samples <= 0 || max_frames <= 0) return -1;
  if (step_ms != 10 && step_ms != 20) return -2;

  struct FrontendConfig cfg;
  memset(&cfg, 0, sizeof(cfg));
  cfg.window.size_ms = 30;
  cfg.window.step_size_ms = (size_t)step_ms;
  cfg.filterbank.num_channels = 40;
  cfg.filterbank.lower_band_limit = 125.0f;
  cfg.filterbank.upper_band_limit = 7500.0f;
  cfg.noise_reduction.smoothing_bits = 10;
  cfg.noise_reduction.even_smoothing = 0.025f;
  cfg.noise_reduction.odd_smoothing = 0.06f;
  cfg.noise_reduction.min_signal_remaining = 0.05f;
  cfg.pcan_gain_control.enable_pcan = 1;
  cfg.pcan_gain_control.strength = 0.95f;
  cfg.pcan_gain_control.offset = 80.0f;
  cfg.pcan_gain_control.gain_bits = 21;
  cfg.log_scale.enable_log = 1;
  cfg.log_scale.scale_shift = 6;

  struct FrontendState state;
  if (!FrontendPopulateState(&cfg, &state, 16000)) return -3;

  const int hop = step_ms * 16;
  int frames = 0;
  for (int pos = 0; pos + hop <= num_samples && frames < max_frames; pos += hop) {
    size_t used = 0;
    struct FrontendOutput feat = FrontendProcessSamples(&state, pcm + pos, (size_t)hop, &used);
    if (feat.size == 40) {
      memcpy(out + (size_t)frames * 40, feat.values, 40 * sizeof(uint16_t));
      frames++;
    }
  }

  FrontendFreeStateContents(&state);
  return frames;
}
