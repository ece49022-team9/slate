#include <Arduino.h>
#include <atomic>
#include <math.h>
#include <new>
#include <string.h>
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "frontend.h"
#include "frontend_util.h"
#include "tensorflow/lite/micro/micro_allocator.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/micro/micro_resource_variable.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "cloud.h"
#include "console.h"
#include "mic.h"
#include "slate_state.h"
#include "speaker.h"
#include "wake.h"
#include "wake_logic.h"
#include "wake_model.h"

static constexpr size_t BUFFER_SAMPLES = MIC_SAMPLE_HZ;
static constexpr size_t ARENA_BYTES = 32 * 1024;
static constexpr size_t VARIABLE_ARENA_BYTES = 1024;
static constexpr uint32_t REPORT_US = 10000000;
static constexpr uint32_t SCORE_US = 500000;
static constexpr int64_t TURN_SETTLE_US = 500000;
static constexpr float PREEMPH_ALPHA = 0.70f;
static constexpr float PREEMPH_GAIN = 1.0f / (1.0f - 0.5f * PREEMPH_ALPHA);

static StreamBufferHandle_t buffer;
static int8_t* feature_ring;
static std::atomic<bool> enabled{true};
static std::atomic<bool> test_mode{false};
static std::atomic<bool> feeding{false};
static std::atomic<uint32_t> dropped{0};
static float previous_input;
static float previous_output;

static FrontendState frontend;
static tflite::MicroInterpreter* interpreter;
static TfLiteTensor* input;
static TfLiteTensor* output;
static uint8_t stride;

struct Perf {
  uint32_t inferences = 0;
  uint64_t infer_us = 0;
  uint32_t infer_max = 0;
  uint64_t frontend_us = 0;
  uint32_t frontend_max = 0;
  uint32_t frames = 0;
  uint32_t skipped = 0;
  int64_t since = 0;
};

static bool start_frontend() {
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
  return FrontendPopulateState(&config, &frontend, MIC_SAMPLE_HZ);
}

static bool start_model() {
  static tflite::MicroMutableOpResolver<20> resolver;
  bool ops = resolver.AddCallOnce() == kTfLiteOk && resolver.AddVarHandle() == kTfLiteOk &&
             resolver.AddReshape() == kTfLiteOk && resolver.AddReadVariable() == kTfLiteOk &&
             resolver.AddStridedSlice() == kTfLiteOk && resolver.AddConcatenation() == kTfLiteOk &&
             resolver.AddAssignVariable() == kTfLiteOk && resolver.AddConv2D() == kTfLiteOk &&
             resolver.AddMul() == kTfLiteOk && resolver.AddAdd() == kTfLiteOk &&
             resolver.AddMean() == kTfLiteOk && resolver.AddFullyConnected() == kTfLiteOk &&
             resolver.AddLogistic() == kTfLiteOk && resolver.AddQuantize() == kTfLiteOk &&
             resolver.AddDepthwiseConv2D() == kTfLiteOk &&
             resolver.AddAveragePool2D() == kTfLiteOk && resolver.AddMaxPool2D() == kTfLiteOk &&
             resolver.AddPad() == kTfLiteOk && resolver.AddPack() == kTfLiteOk &&
             resolver.AddSplitV() == kTfLiteOk;
  if (!ops) {
    console_line("slate.wake.error: could not register model operators");
    return false;
  }
  const uint8_t* model_bytes = wake_model_data;
  bool internal_model = false;
  uint8_t* copy = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, wake_model_size, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  if (copy) {
    memcpy(copy, wake_model_data, wake_model_size);
    model_bytes = copy;
    internal_model = true;
  }
  const tflite::Model* model = tflite::GetModel(model_bytes);
  if (model->version() != TFLITE_SCHEMA_VERSION) {
    console_printf("slate.wake.error: model schema %lu, firmware expects %d\n",
                   static_cast<unsigned long>(model->version()), TFLITE_SCHEMA_VERSION);
    return false;
  }
  uint8_t* variables = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, VARIABLE_ARENA_BYTES, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  if (!variables) {
    variables = static_cast<uint8_t*>(
        heap_caps_aligned_alloc(16, VARIABLE_ARENA_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  }
  bool internal_arena = true;
  uint8_t* arena = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, ARENA_BYTES, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  if (!arena) {
    internal_arena = false;
    arena = static_cast<uint8_t*>(
        heap_caps_aligned_alloc(16, ARENA_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  }
  if (!variables || !arena) {
    console_line("slate.wake.error: could not allocate the model arena");
    return false;
  }
  tflite::MicroAllocator* allocator = tflite::MicroAllocator::Create(variables, VARIABLE_ARENA_BYTES);
  tflite::MicroResourceVariables* resources = tflite::MicroResourceVariables::Create(allocator, 20);
  interpreter = new (std::nothrow)
      tflite::MicroInterpreter(model, resolver, arena, ARENA_BYTES, resources);
  if (!interpreter || interpreter->AllocateTensors() != kTfLiteOk) {
    console_line("slate.wake.error: could not allocate model tensors");
    return false;
  }
  input = interpreter->input(0);
  output = interpreter->output(0);
  bool shape = input->type == kTfLiteInt8 && input->dims->size == 3 && input->dims->data[0] == 1 &&
               input->dims->data[2] == int(WAKE_FEATURES) && output->type == kTfLiteUInt8 &&
               output->dims->size == 2 && output->dims->data[1] == 1;
  float scale = input->params.scale;
  bool quantized = fabsf(scale - 26.0f / 256.0f) < 0.002f && input->params.zero_point == -128;
  if (!shape || !quantized) {
    console_printf("slate.wake.error: model input type=%d dims=%d scale=%.5f zero=%ld does not "
                   "match the feature pipeline\n",
                   int(input->type), input->dims->size, scale, long(input->params.zero_point));
    return false;
  }
  stride = uint8_t(input->dims->data[1]);
  console_printf("slate.wake: model %s %u bytes in %s, arena %u of %u bytes in %s, stride %u, "
                 "cutoff %u, window %u\n",
                 wake_model_name, unsigned(wake_model_size),
                 internal_model ? "internal RAM" : "flash",
                 unsigned(interpreter->arena_used_bytes()), unsigned(ARENA_BYTES),
                 internal_arena ? "internal RAM" : "PSRAM", unsigned(stride),
                 unsigned(wake_model_cutoff), unsigned(wake_model_window));
  return true;
}

static void report(Perf& perf, float floor_db, int64_t now) {
  int64_t span = now - perf.since;
  if (span <= 0) return;
  uint64_t busy = perf.infer_us + perf.frontend_us;
  console_printf("slate.wake.perf: inferences=%lu infer_us=%lu/%lu frontend_us=%lu/%lu cpu=%.2f%% "
                 "skipped=%lu floor_db=%.1f dropped=%lu stack=%u psram_free=%u internal_free=%u\n",
                 static_cast<unsigned long>(perf.inferences),
                 static_cast<unsigned long>(perf.inferences ? perf.infer_us / perf.inferences : 0),
                 static_cast<unsigned long>(perf.infer_max),
                 static_cast<unsigned long>(perf.frames ? perf.frontend_us / perf.frames : 0),
                 static_cast<unsigned long>(perf.frontend_max), 100.0 * double(busy) / double(span),
                 static_cast<unsigned long>(perf.skipped), floor_db,
                 static_cast<unsigned long>(dropped.exchange(0)),
                 unsigned(uxTaskGetStackHighWaterMark(nullptr)),
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_SPIRAM)),
                 unsigned(heap_caps_get_free_size(MALLOC_CAP_INTERNAL)));
  perf = Perf();
  perf.since = now;
}

static void restart_model(WakeDetector& detector, uint8_t& step) {
  interpreter->Reset();
  FrontendReset(&frontend);
  detector.reset();
  step = 0;
}

static bool infer_feature(const int8_t* row, WakeDetector& detector, uint8_t& step, Perf& perf,
                          uint8_t& score) {
  memcpy(input->data.int8 + WAKE_FEATURES * step, row, WAKE_FEATURES);
  bool inferred = ++step >= stride;
  uint8_t probability = 0;
  if (inferred) {
    step = 0;
    int64_t started = esp_timer_get_time();
    if (interpreter->Invoke() != kTfLiteOk) {
      console_line("slate.wake.error: model invoke failed; wake word off");
      enabled.store(false);
      return false;
    }
    uint32_t infer_us = uint32_t(esp_timer_get_time() - started);
    perf.infer_us += infer_us;
    if (infer_us > perf.infer_max) perf.infer_max = infer_us;
    ++perf.inferences;
    probability = output->data.uint8[0];
  }
  bool heard = detector.step(inferred, probability);
  uint8_t average = heard ? 255 : detector.average();
  if (average > score) score = average;
  return heard;
}

static void run(void*) {
  WakeDetector detector({wake_model_cutoff, wake_model_window, WAKE_DEFAULTS.warmup});
  Endpointer endpointer(ENDPOINT_DEFAULTS);
  EnergyGate energy_gate(ENERGY_GATE_DEFAULTS);
  NoiseFloor floor;
  Perf perf;
  perf.since = esp_timer_get_time();
  int16_t hop[WAKE_HOP_SAMPLES];
  int16_t shaped[WAKE_HOP_SAMPLES];
  int8_t quantized[WAKE_FEATURES];
  float preemph_prev = 0;
  size_t filled = 0;
  size_t ring_head = 0;
  size_t ring_count = 0;
  uint8_t step = 0;
  bool was_armed = false;
  bool turn = false;
  int64_t turn_at = 0;
  uint8_t score = 0;
  int64_t score_at = 0;
  for (;;) {
    SlateState state = slate_get_state();
    bool armed = wake_armed({enabled.load(), state, cloud_live(), speaker_playing()});
    if (turn && (state == SLATE_MUTE ||
                 (state != SLATE_LISTEN && esp_timer_get_time() - turn_at > TURN_SETTLE_US))) {
      turn = false;
      console_printf("slate.wake: turn left listening after %.1f s\n", endpointer.frames() / 100.0f);
    }
    feeding.store(armed || turn);
    if (armed && !was_armed) {
      xStreamBufferReset(buffer);
      filled = 0;
      ring_head = 0;
      ring_count = 0;
      preemph_prev = 0;
      energy_gate.reset();
      restart_model(detector, step);
    }
    was_armed = armed;
    size_t got = xStreamBufferReceive(buffer, hop + filled, (WAKE_HOP_SAMPLES - filled) * sizeof(int16_t),
                                      pdMS_TO_TICKS(50));
    filled += got / sizeof(int16_t);
    if (filled < WAKE_HOP_SAMPLES) continue;
    filled = 0;
    float level = wake_level_db(hop, WAKE_HOP_SAMPLES);
    int64_t now = esp_timer_get_time();
    if (turn && state == SLATE_LISTEN) {
      EndpointAction action = endpointer.step(level);
      if (action == EndpointAction::FINISH) {
        console_printf("slate.wake: request ended after %.1f s\n", endpointer.frames() / 100.0f);
        slate_request_state_from(SLATE_LISTEN, SLATE_TRANSCRIBE);
        turn = false;
      } else if (action == EndpointAction::ABANDON) {
        console_line("slate.wake: no request heard after the wake word");
        slate_request_state_from(SLATE_LISTEN, IDLE);
        turn = false;
      }
    }
    if (!armed) continue;
    floor.update(level);
    for (size_t i = 0; i < WAKE_HOP_SAMPLES; ++i) {
      float current = float(hop[i]);
      float emphasized = (current - PREEMPH_ALPHA * preemph_prev) * PREEMPH_GAIN;
      preemph_prev = current;
      if (emphasized > 32767.0f) emphasized = 32767.0f;
      if (emphasized < -32768.0f) emphasized = -32768.0f;
      shaped[i] = int16_t(emphasized);
    }
    int64_t started = esp_timer_get_time();
    size_t used = 0;
    FrontendOutput features = FrontendProcessSamples(&frontend, shaped, WAKE_HOP_SAMPLES, &used);
    uint32_t frontend_us = uint32_t(esp_timer_get_time() - started);
    perf.frontend_us += frontend_us;
    if (frontend_us > perf.frontend_max) perf.frontend_max = frontend_us;
    ++perf.frames;
    bool has_features = features.size == WAKE_FEATURES;
    if (has_features) {
      for (size_t i = 0; i < WAKE_FEATURES; ++i) quantized[i] = wake_quantize(features.values[i]);
    }
    EnergyState energy = energy_gate.step(level, floor.value());
    if (energy == EnergyState::QUIET) {
      if (has_features) {
        memcpy(feature_ring + ring_head * WAKE_FEATURES, quantized, WAKE_FEATURES);
        ring_head = (ring_head + 1) % WAKE_PREROLL_HOPS;
        if (ring_count < WAKE_PREROLL_HOPS) ++ring_count;
      }
      ++perf.skipped;
      if (now - perf.since >= REPORT_US) report(perf, floor.value(), now);
      continue;
    }
    bool heard = false;
    if (energy == EnergyState::WAKE && ring_count > 0) {
      size_t start = (ring_head + WAKE_PREROLL_HOPS - ring_count) % WAKE_PREROLL_HOPS;
      for (size_t i = 0; i < ring_count && !heard && enabled.load(); ++i) {
        const int8_t* past = feature_ring + ((start + i) % WAKE_PREROLL_HOPS) * WAKE_FEATURES;
        heard = infer_feature(past, detector, step, perf, score);
      }
      ring_count = 0;
      ring_head = 0;
    }
    if (!heard && has_features && enabled.load()) {
      heard = infer_feature(quantized, detector, step, perf, score);
    }
    if (test_mode.load() && now - score_at >= SCORE_US) {
      if (score >= 64) console_printf("slate.wake.score: %.2f\n", score / 255.0f);
      score = 0;
      score_at = now;
    }
    if (heard) {
      bool testing = test_mode.load();
      console_printf("slate.wake: heard hey slate%s\n", testing ? " (test mode, no turn)" : "");
      if (!testing && slate_request_state_from(IDLE, SLATE_LISTEN)) {
        turn = true;
        turn_at = now;
        endpointer.start(floor.value());
        feeding.store(true);
      }
    }
    if (now - perf.since >= REPORT_US) report(perf, floor.value(), now);
  }
}

void wake_start() {
  configASSERT(!buffer);
  buffer = xStreamBufferCreateWithCaps(BUFFER_SAMPLES * sizeof(int16_t), sizeof(int16_t),
                                       MALLOC_CAP_SPIRAM);
  feature_ring = static_cast<int8_t*>(
      heap_caps_malloc(WAKE_PREROLL_HOPS * WAKE_FEATURES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  configASSERT(buffer && feature_ring);
  if (!start_frontend()) {
    console_line("slate.wake.error: could not start the feature frontend; wake word off");
    enabled.store(false);
    return;
  }
  if (!start_model()) {
    console_line("slate.wake.error: wake word off");
    enabled.store(false);
    return;
  }
  configASSERT(xTaskCreatePinnedToCoreWithCaps(run, "Wake", 12288, nullptr, 2, nullptr, 1,
                                               MALLOC_CAP_SPIRAM) == pdPASS);
  console_line("slate.wake: listening for hey slate on the device only; w toggles it, q toggles test mode");
}

void wake_submit(const int16_t* stereo, size_t frames) {
  if (!buffer || !feeding.load() || !stereo || !frames) {
    previous_input = 0;
    previous_output = 0;
    return;
  }
  MicChannel channel = mic_channel();
  int16_t mono[MIC_FRAME_SAMPLES];
  if (frames > MIC_FRAME_SAMPLES) frames = MIC_FRAME_SAMPLES;
  for (size_t i = 0; i < frames; ++i) {
    float sample = channel == MicChannel::MIX
                       ? (int32_t(stereo[2 * i]) + int32_t(stereo[2 * i + 1])) / 2.0f
                       : stereo[2 * i + (channel == MicChannel::RIGHT)];
    float filtered = sample - previous_input + 0.995f * previous_output;
    previous_input = sample;
    previous_output = filtered;
    filtered *= MIC_GAIN;
    if (filtered > 32767) filtered = 32767;
    if (filtered < -32768) filtered = -32768;
    mono[i] = int16_t(filtered);
  }
  size_t bytes = frames * sizeof(int16_t);
  if (xStreamBufferSend(buffer, mono, bytes, 0) != bytes) dropped.fetch_add(1);
}

void wake_toggle() {
  bool now = !enabled.load();
  if (now && !interpreter) {
    console_line("slate.wake: the model did not load, so the wake word stays off");
    return;
  }
  enabled.store(now);
  console_printf("slate.wake: %s\n", now ? "on" : "off");
}

void wake_toggle_test() {
  bool now = !test_mode.load();
  test_mode.store(now);
  console_printf("slate.wake: test mode %s\n", now ? "on, detections start no turn" : "off");
}
