#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <vector>

#include "frontend.h"
#include "frontend_util.h"
#include "tensorflow/lite/micro/micro_allocator.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/micro/micro_resource_variable.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "wake_logic.h"
#include "wake_model.h"

static std::vector<int16_t> read_wav(const char* path) {
  FILE* f = fopen(path, "rb");
  if (!f) {
    fprintf(stderr, "cannot open %s\n", path);
    exit(1);
  }
  fseek(f, 0, SEEK_END);
  long sz = ftell(f);
  fseek(f, 44, SEEK_SET);
  size_t samples = (sz - 44) / 2;
  std::vector<int16_t> pcm(samples);
  if (fread(pcm.data(), 2, samples, f) != samples) {
    fprintf(stderr, "short read %s\n", path);
    exit(1);
  }
  fclose(f);
  return pcm;
}

struct SimConfig {
  bool use_preemph = true;
  float preemph_alpha = 0.70f;
  bool use_energy_gate = true;
  float gate_margin_db = 12.0f;
  bool do_reset_between = false;
  int extra_gain_num = 1;
  int extra_gain_den = 1;
};

int main(int argc, char** argv) {
  if (argc < 3) {
    fprintf(stderr, "usage: sim_wake <mode> <noise.wav> [clip.wav ...]\n");
    return 1;
  }
  std::string mode = argv[1];
  SimConfig cfg;
  if (mode == "board") {
  } else if (mode == "board_reset") {
    cfg.do_reset_between = true;
  } else if (mode == "nogate") {
    cfg.use_energy_gate = false;
  } else if (mode == "nopreemph") {
    cfg.use_preemph = false;
    cfg.use_energy_gate = false;
  } else if (mode == "nogate_gain2") {
    cfg.use_energy_gate = false;
    cfg.extra_gain_num = 2;
  } else if (mode == "nogate_gain4") {
    cfg.use_energy_gate = false;
    cfg.extra_gain_num = 4;
  }

  FrontendConfig fcfg = {};
  fcfg.window.size_ms = 30;
  fcfg.window.step_size_ms = 10;
  fcfg.filterbank.num_channels = WAKE_FEATURES;
  fcfg.filterbank.lower_band_limit = 125.0f;
  fcfg.filterbank.upper_band_limit = 7500.0f;
  fcfg.noise_reduction.smoothing_bits = 10;
  fcfg.noise_reduction.even_smoothing = 0.025f;
  fcfg.noise_reduction.odd_smoothing = 0.06f;
  fcfg.noise_reduction.min_signal_remaining = 0.05f;
  fcfg.pcan_gain_control.enable_pcan = 1;
  fcfg.pcan_gain_control.strength = 0.95f;
  fcfg.pcan_gain_control.offset = 80.0f;
  fcfg.pcan_gain_control.gain_bits = 21;
  fcfg.log_scale.enable_log = 1;
  fcfg.log_scale.scale_shift = 6;
  FrontendState frontend;
  if (!FrontendPopulateState(&fcfg, &frontend, 16000)) return 2;

  static tflite::MicroMutableOpResolver<20> resolver;
  resolver.AddCallOnce();
  resolver.AddVarHandle();
  resolver.AddReshape();
  resolver.AddReadVariable();
  resolver.AddStridedSlice();
  resolver.AddConcatenation();
  resolver.AddAssignVariable();
  resolver.AddConv2D();
  resolver.AddMul();
  resolver.AddAdd();
  resolver.AddMean();
  resolver.AddFullyConnected();
  resolver.AddLogistic();
  resolver.AddQuantize();
  resolver.AddDepthwiseConv2D();
  resolver.AddAveragePool2D();
  resolver.AddMaxPool2D();
  resolver.AddPad();
  resolver.AddPack();
  resolver.AddSplitV();

  alignas(16) static uint8_t var_arena[4096];
  alignas(16) static uint8_t tensor_arena[64 * 1024];
  const tflite::Model* model = tflite::GetModel(wake_model_data);
  tflite::MicroAllocator* allocator = tflite::MicroAllocator::Create(var_arena, sizeof(var_arena));
  tflite::MicroResourceVariables* resources = tflite::MicroResourceVariables::Create(allocator, 20);
  tflite::MicroInterpreter interpreter(model, resolver, tensor_arena, sizeof(tensor_arena), resources);
  if (interpreter.AllocateTensors() != kTfLiteOk) return 3;

  TfLiteTensor* input = interpreter.input(0);
  TfLiteTensor* output = interpreter.output(0);
  uint8_t stride = uint8_t(input->dims->data[1]);

  WakeDetector detector({wake_model_cutoff, wake_model_window, WAKE_DEFAULTS.warmup});
  EnergyGate energy_gate({cfg.gate_margin_db, -64.0f, 180, 150});
  NoiseFloor floor;
  std::vector<int8_t> feature_ring(WAKE_PREROLL_HOPS * WAKE_FEATURES);
  float preemph_prev = 0;
  float preemph_gain = 1.0f / (1.0f - 0.5f * cfg.preemph_alpha);
  size_t ring_head = 0;
  size_t ring_count = 0;
  uint8_t step = 0;

  interpreter.Reset();
  FrontendReset(&frontend);
  detector.reset();

  auto feed_samples = [&](const std::vector<int16_t>& pcm, uint8_t& max_prob, uint8_t& max_avg,
                          bool& any_heard, int& skipped_hops, int& active_hops) {
    max_prob = 0;
    max_avg = 0;
    any_heard = false;
    skipped_hops = 0;
    active_hops = 0;
    int16_t shaped[WAKE_HOP_SAMPLES];
    int8_t quantized[WAKE_FEATURES];

    auto infer_row = [&](const int8_t* row) -> bool {
      memcpy(input->data.int8 + WAKE_FEATURES * step, row, WAKE_FEATURES);
      bool inferred = ++step >= stride;
      uint8_t prob = 0;
      if (inferred) {
        step = 0;
        if (interpreter.Invoke() != kTfLiteOk) exit(4);
        prob = output->data.uint8[0];
        if (prob > max_prob) max_prob = prob;
      }
      bool heard = detector.step(inferred, prob);
      uint8_t avg = heard ? 255 : detector.average();
      if (avg > max_avg) max_avg = avg;
      if (heard) any_heard = true;
      return heard;
    };

    for (size_t pos = 0; pos + WAKE_HOP_SAMPLES <= pcm.size(); pos += WAKE_HOP_SAMPLES) {
      const int16_t* hop = pcm.data() + pos;
      float lvl = wake_level_db(hop, WAKE_HOP_SAMPLES);
      floor.update(lvl);
      for (size_t i = 0; i < WAKE_HOP_SAMPLES; ++i) {
        float cur = float(hop[i]) * cfg.extra_gain_num / float(cfg.extra_gain_den);
        if (cur > 32767.0f) cur = 32767.0f;
        if (cur < -32768.0f) cur = -32768.0f;
        if (cfg.use_preemph) {
          float emp = (cur - cfg.preemph_alpha * preemph_prev) * preemph_gain;
          preemph_prev = cur;
          if (emp > 32767.0f) emp = 32767.0f;
          if (emp < -32768.0f) emp = -32768.0f;
          shaped[i] = int16_t(emp);
        } else {
          shaped[i] = int16_t(cur);
        }
      }
      size_t used = 0;
      FrontendOutput feat = FrontendProcessSamples(&frontend, shaped, WAKE_HOP_SAMPLES, &used);
      bool has_feat = feat.size == WAKE_FEATURES;
      if (has_feat) {
        for (size_t i = 0; i < WAKE_FEATURES; ++i) quantized[i] = wake_quantize(feat.values[i]);
      }
      EnergyState es = cfg.use_energy_gate ? energy_gate.step(lvl, floor.value()) : EnergyState::ACTIVE;
      if (es == EnergyState::QUIET) {
        if (has_feat) {
          memcpy(feature_ring.data() + ring_head * WAKE_FEATURES, quantized, WAKE_FEATURES);
          ring_head = (ring_head + 1) % WAKE_PREROLL_HOPS;
          if (ring_count < WAKE_PREROLL_HOPS) ++ring_count;
        }
        ++skipped_hops;
        continue;
      }
      ++active_hops;
      bool heard = false;
      if (es == EnergyState::WAKE && ring_count > 0) {
        size_t start = (ring_head + WAKE_PREROLL_HOPS - ring_count) % WAKE_PREROLL_HOPS;
        for (size_t i = 0; i < ring_count && !heard; ++i) {
          const int8_t* past = feature_ring.data() + ((start + i) % WAKE_PREROLL_HOPS) * WAKE_FEATURES;
          heard = infer_row(past);
        }
        ring_count = 0;
        ring_head = 0;
      }
      if (!heard && has_feat) {
        infer_row(quantized);
      }
    }
  };

  std::vector<int16_t> noise = read_wav(argv[2]);
  uint8_t dummy_p, dummy_a;
  bool dummy_h;
  int dummy_s, dummy_act;
  feed_samples(noise, dummy_p, dummy_a, dummy_h, dummy_s, dummy_act);

  for (int i = 3; i < argc; ++i) {
    if (cfg.do_reset_between) {
      ring_head = 0;
      ring_count = 0;
      preemph_prev = 0;
      energy_gate.reset();
      interpreter.Reset();
      FrontendReset(&frontend);
      detector.reset();
      step = 0;
      feed_samples(noise, dummy_p, dummy_a, dummy_h, dummy_s, dummy_act);
    }
    std::vector<int16_t> clip = read_wav(argv[i]);
    uint8_t mp, ma;
    bool heard;
    int sk, act;
    feed_samples(clip, mp, ma, heard, sk, act);
    printf("%-45s heard=%d max_prob=%3u (%.2f) max_avg=%3u (%.2f) active=%3d skipped=%3d floor=%.1f\n",
           argv[i], heard ? 1 : 0, mp, mp / 255.0, ma, ma / 255.0, act, sk, floor.value());
    std::vector<int16_t> gap(noise.begin(), noise.begin() + std::min<size_t>(noise.size(), 16000));
    feed_samples(gap, dummy_p, dummy_a, dummy_h, dummy_s, dummy_act);
  }
  return 0;
}
