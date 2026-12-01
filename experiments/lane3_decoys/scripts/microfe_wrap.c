#include <stdint.h>
#include <stddef.h>
#include "frontend.h"
#include "frontend_util.h"

int extract_features_10ms(const int16_t* pcm, int num_samples, uint16_t* out_feat, int max_frames) {
  struct FrontendConfig cfg = {0};
  cfg.window.size_ms = 30;
  cfg.window.step_size_ms = 10;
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
  if (!FrontendPopulateState(&cfg, &state, 16000)) {
    return -1;
  }

  int count = 0;
  for (int pos = 0; pos + 160 <= num_samples && count < max_frames; pos += 160) {
    size_t used = 0;
    struct FrontendOutput feat = FrontendProcessSamples(&state, pcm + pos, 160, &used);
    if (feat.size == 40) {
      uint16_t* dst = out_feat + count * 40;
      for (int k = 0; k < 40; ++k) {
        dst[k] = feat.values[k];
      }
      ++count;
    }
  }
  FrontendFreeStateContents(&state);
  return count;
}
