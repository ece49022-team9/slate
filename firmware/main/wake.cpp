#include <Arduino.h>
#include <atomic>
#include <math.h>
#include <new>
#include <string.h>
#include "esp_heap_caps.h"
#if __has_include("esp_memory_utils.h")
#include "esp_memory_utils.h"
#endif
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "frontend.h"
#include "frontend_util.h"
#include "tensorflow/lite/micro/micro_allocator.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/micro/micro_resource_variable.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "ble_setup.h"
#include "cloud.h"
#include "console.h"
#include "mic.h"
#include "portal_setup.h"
#include "slate_state.h"
#include "speaker.h"
#include "wake.h"
#include "wake_logic.h"
#include "wake_model.h"

static constexpr size_t BUFFER_SAMPLES = MIC_SAMPLE_HZ;
static constexpr size_t ARENA_BYTES = 40 * 1024;
static constexpr size_t VARIABLE_ARENA_BYTES = 1024;
static constexpr uint32_t REPORT_US = 10000000;
static constexpr uint32_t SCORE_US = 500000;
static constexpr int64_t TURN_SETTLE_US = 500000;

enum class TraceMode : uint8_t { OFF = 0, FEATURES = 1, FEATURES_PCM = 2 };

static SemaphoreHandle_t stream_lock;
static StreamBufferHandle_t buffer;
static std::atomic<bool> enabled{true};
static std::atomic<bool> test_mode{false};
static std::atomic<bool> feeding{false};
static std::atomic<uint32_t> dropped{0};
static std::atomic<float> ambient_floor_db{-70.0f};
static std::atomic<uint8_t> requested_trace{uint8_t(TraceMode::OFF)};
static std::atomic<uint32_t> trace_generation{0};
static float previous_input;
static float previous_output;

static FrontendState frontend;
static bool internal_frontend;
static tflite::MicroInterpreter* interpreter;
static TfLiteTensor* input;
static TfLiteTensor* output;
static uint8_t stride;
static uint32_t model_crc;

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

static void reset_stream(bool keep_feeding) {
  xSemaphoreTake(stream_lock, portMAX_DELAY);
  feeding.store(false);
  previous_input = 0;
  previous_output = 0;
  xStreamBufferReset(buffer);
  feeding.store(keep_feeding);
  xSemaphoreGive(stream_lock);
}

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
  if (!FrontendPopulateState(&config, &frontend, MIC_SAMPLE_HZ)) return false;
#if __has_include("esp_memory_utils.h")
  internal_frontend = esp_ptr_internal(frontend.fft.scratch) &&
                      esp_ptr_internal(frontend.window.input) &&
                      esp_ptr_internal(frontend.pcan_gain_control.gain_lut);
#else
  internal_frontend = true;
#endif
  return true;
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
  model_crc = wake_crc32(wake_model_data, wake_model_size, 0);
  const uint8_t* model_bytes = wake_model_data;
  const char* model_place = "flash";
  uint8_t* copy = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, wake_model_size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  if (copy) {
    memcpy(copy, wake_model_data, wake_model_size);
    model_bytes = copy;
    model_place = "PSRAM";
  }
  const tflite::Model* model = tflite::GetModel(model_bytes);
  if (model->version() != TFLITE_SCHEMA_VERSION) {
    if (copy) heap_caps_free(copy);
    console_printf("slate.wake.error: model schema %lu, firmware expects %d\n",
                   static_cast<unsigned long>(model->version()), TFLITE_SCHEMA_VERSION);
    return false;
  }
  uint8_t* variables = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, VARIABLE_ARENA_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  bool psram_arena = true;
  uint8_t* arena = static_cast<uint8_t*>(
      heap_caps_aligned_alloc(16, ARENA_BYTES, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
#ifndef BOARD_HAS_PSRAM
  if (!variables) {
    variables = static_cast<uint8_t*>(
        heap_caps_aligned_alloc(16, VARIABLE_ARENA_BYTES, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  }
  if (!arena) {
    psram_arena = false;
    arena = static_cast<uint8_t*>(
        heap_caps_aligned_alloc(16, ARENA_BYTES, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
  }
#endif
  if (!variables || !arena) {
    if (copy) heap_caps_free(copy);
    if (variables) heap_caps_free(variables);
    if (arena) heap_caps_free(arena);
    console_line("slate.wake.error: could not allocate the model arena");
    return false;
  }
  tflite::MicroAllocator* allocator = tflite::MicroAllocator::Create(variables, VARIABLE_ARENA_BYTES);
  tflite::MicroResourceVariables* resources =
      allocator ? tflite::MicroResourceVariables::Create(allocator, 20) : nullptr;
  alignas(tflite::MicroInterpreter) static uint8_t interp_buf[sizeof(tflite::MicroInterpreter)];
  tflite::MicroInterpreter* candidate =
      (allocator && resources)
          ? new (interp_buf)
                tflite::MicroInterpreter(model, resolver, arena, ARENA_BYTES, resources)
          : nullptr;
  if (!candidate || candidate->AllocateTensors() != kTfLiteOk) {
    if (candidate) candidate->~MicroInterpreter();
    if (copy) heap_caps_free(copy);
    heap_caps_free(variables);
    heap_caps_free(arena);
    console_line("slate.wake.error: could not allocate model tensors");
    return false;
  }
  input = candidate->input(0);
  output = candidate->output(0);
  bool shape = input && output && input->type == kTfLiteInt8 && input->dims->size == 3 &&
               input->dims->data[0] == 1 && input->dims->data[1] >= 1 &&
               input->dims->data[1] <= 32 && input->dims->data[2] == int(WAKE_FEATURES) &&
               output->type == kTfLiteUInt8 && output->dims->size == 2 &&
               output->dims->data[1] == 1;
  float scale = input ? input->params.scale : 0.0f;
  bool quantized = input && fabsf(scale - 26.0f / 256.0f) < 0.002f &&
                   input->params.zero_point == -128;
  if (!shape || !quantized) {
    console_printf("slate.wake.error: model input type=%d dims=%d scale=%.5f zero=%ld does not "
                   "match the feature pipeline\n",
                   input ? int(input->type) : -1, input ? input->dims->size : -1, scale,
                   input ? long(input->params.zero_point) : 0L);
    candidate->~MicroInterpreter();
    input = nullptr;
    output = nullptr;
    if (copy) heap_caps_free(copy);
    heap_caps_free(variables);
    heap_caps_free(arena);
    return false;
  }
  interpreter = candidate;
  stride = uint8_t(input->dims->data[1]);
  console_printf("slate.wake: model %s %u bytes in %s, arena %u of %u bytes in %s, frontend in %s, "
                 "stride %u, cutoff %u, window %u\n",
                 wake_model_name, unsigned(wake_model_size), model_place,
                 unsigned(interpreter->arena_used_bytes()), unsigned(ARENA_BYTES),
                 psram_arena ? "PSRAM" : "internal RAM",
                 internal_frontend ? "internal RAM" : "PSRAM", unsigned(stride),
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

static void restart_model(WakeDetector& detector, uint8_t& step, bool& was_disarmed) {
  interpreter->Reset();
  FrontendReset(&frontend);
  detector.reset();
  step = 0;
  was_disarmed = false;
}

static void emit_trace_begin(uint32_t epoch, bool include_pcm) {
  char line[192];
  int n = snprintf(
      line, sizeof(line),
      "slate.wake.trace.begin: epoch=%lu model_crc=%08lx model_size=%u stride=%u cutoff=%u "
      "window=%u warmup=%u pcm=%u\r\n",
      static_cast<unsigned long>(epoch), static_cast<unsigned long>(model_crc),
      unsigned(wake_model_size), unsigned(stride), unsigned(wake_model_cutoff),
      unsigned(wake_model_window), unsigned(WAKE_DEFAULTS.warmup), include_pcm ? 1u : 0u);
  if (n > 0 && size_t(n) < sizeof(line)) console_write_whole(line, size_t(n), 50);
}

static void emit_trace_end(uint32_t epoch, uint32_t hops, uint32_t dropped_traces) {
  char line[128];
  int n = snprintf(line, sizeof(line),
                   "slate.wake.trace.end: epoch=%lu hops=%lu dropped=%lu\r\n",
                   static_cast<unsigned long>(epoch), static_cast<unsigned long>(hops),
                   static_cast<unsigned long>(dropped_traces));
  if (n > 0 && size_t(n) < sizeof(line)) console_write_whole(line, size_t(n), 50);
}

static void run(void*) {
  WakeDetector detector({wake_model_cutoff, wake_model_window, WAKE_DEFAULTS.warmup});
  Endpointer endpointer(ENDPOINT_DEFAULTS);
  NoiseFloor floor;
  Perf perf;
  perf.since = esp_timer_get_time();
  int16_t hop[WAKE_HOP_SAMPLES];
  int8_t quantized[WAKE_FEATURES];
  char trace_line[WAKE_TRACE_LINE_MAX];
  size_t filled = 0;
  uint8_t step = 0;
  bool cold = true;
  bool was_disarmed = false;
  bool turn = false;
  int64_t turn_at = 0;
  uint8_t score = 0;
  int64_t score_at = 0;
  TraceMode active_trace = TraceMode::OFF;
  uint32_t seen_trace_gen = 0;
  uint32_t trace_epoch = 0;
  uint32_t trace_seq = 0;
  uint32_t trace_hops = 0;
  uint32_t trace_dropped = 0;

  for (;;) {
    SlateState state = slate_get_state();
    if (turn && (state == SLATE_MUTE ||
                 (state != SLATE_LISTEN && esp_timer_get_time() - turn_at > TURN_SETTLE_US))) {
      turn = false;
      console_printf("slate.wake: turn left listening after %.1f s\n", endpointer.frames() / 100.0f);
    }
    bool active = enabled.load() && state != SLATE_MUTE;
    if (!active) {
      if (feeding.load()) reset_stream(false);
      if (active_trace != TraceMode::OFF) {
        emit_trace_end(trace_epoch, trace_hops, trace_dropped);
        active_trace = TraceMode::OFF;
        if (TraceMode(requested_trace.load()) == TraceMode::OFF) {
          seen_trace_gen = trace_generation.load();
        }
      }
      cold = true;
      vTaskDelay(pdMS_TO_TICKS(20));
      continue;
    }

    TraceMode want_trace = TraceMode(requested_trace.load());
    uint32_t gen = trace_generation.load();
    bool trace_changed = want_trace != active_trace || gen != seen_trace_gen;
    if ((cold || trace_changed) && active_trace != TraceMode::OFF) {
      emit_trace_end(trace_epoch, trace_hops, trace_dropped);
      active_trace = TraceMode::OFF;
    }
    if (cold || (trace_changed && want_trace != TraceMode::OFF)) {
      cold = false;
      reset_stream(true);
      filled = 0;
      restart_model(detector, step, was_disarmed);
      score = 0;
      int64_t now = esp_timer_get_time();
      score_at = now;
      perf = Perf();
      perf.since = now;
      seen_trace_gen = gen;
      if (want_trace != TraceMode::OFF) {
        active_trace = want_trace;
        ++trace_epoch;
        trace_seq = 0;
        trace_hops = 0;
        trace_dropped = 0;
        emit_trace_begin(trace_epoch, active_trace == TraceMode::FEATURES_PCM);
      }
    } else {
      if (!feeding.load()) feeding.store(true);
      if (trace_changed) seen_trace_gen = gen;
    }

    size_t got = xStreamBufferReceive(buffer, hop + filled,
                                      (WAKE_HOP_SAMPLES - filled) * sizeof(int16_t),
                                      pdMS_TO_TICKS(50));
    filled += got / sizeof(int16_t);
    if (filled < WAKE_HOP_SAMPLES) continue;
    filled = 0;

    bool hop_enabled = enabled.load();
    state = slate_get_state();
    if (!hop_enabled || state == SLATE_MUTE) continue;

    bool speaking = speaker_playing();
    bool setup_open = !test_mode.load() && (ble_setup_active() || portal_setup_active());
    bool armed = wake_armed({hop_enabled && !setup_open, state, cloud_live(), speaking});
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

    bool has_features = false;
    bool inferred = false;
    uint8_t probability = 0;
    bool heard = false;

    if (speaking) {
      was_disarmed = true;
      detector.disarm(true);
      ++perf.skipped;
    } else {
      floor.update(level);
      ambient_floor_db.store(floor.value());

      int64_t started = esp_timer_get_time();
      size_t used = 0;
      FrontendOutput features = FrontendProcessSamples(&frontend, hop, WAKE_HOP_SAMPLES, &used);
      uint32_t frontend_us = uint32_t(esp_timer_get_time() - started);
      perf.frontend_us += frontend_us;
      if (frontend_us > perf.frontend_max) perf.frontend_max = frontend_us;
      ++perf.frames;
      has_features = features.size == WAKE_FEATURES;
      if (has_features) {
        for (size_t i = 0; i < WAKE_FEATURES; ++i) quantized[i] = wake_quantize(features.values[i]);
      }
      if (!armed) {
        was_disarmed = true;
        detector.disarm(true);
        ++perf.skipped;
      } else {
        if (was_disarmed) {
          was_disarmed = false;
          interpreter->Reset();
          step = 0;
        }
        if (has_features) {
          memcpy(input->data.int8 + WAKE_FEATURES * step, quantized, WAKE_FEATURES);
          inferred = ++step >= stride;
          if (inferred) {
            step = 0;
            int64_t invoke_started = esp_timer_get_time();
            if (interpreter->Invoke() != kTfLiteOk) {
              console_line("slate.wake.error: model invoke failed; wake word off");
              enabled.store(false);
              continue;
            }
            uint32_t infer_us = uint32_t(esp_timer_get_time() - invoke_started);
            perf.infer_us += infer_us;
            if (infer_us > perf.infer_max) perf.infer_max = infer_us;
            ++perf.inferences;
            probability = output->data.uint8[0];
          }
          heard = detector.step(inferred, probability);
          uint8_t average = heard ? 255 : detector.average();
          if (average > score) score = average;
        }
      }
    }

    if (active_trace != TraceMode::OFF) {
      uint8_t flags = (has_features ? WAKE_TRACE_VALID : 0) |
                      (inferred ? WAKE_TRACE_INFERRED : 0) |
                      (heard ? WAKE_TRACE_HEARD : 0) |
                      (armed ? WAKE_TRACE_ARMED : 0) |
                      (active_trace == TraceMode::FEATURES_PCM ? WAKE_TRACE_PCM : 0) |
                      (speaking ? WAKE_TRACE_SPEAKING : 0);
      WakeTraceHop trace_hop = {
          trace_epoch,
          trace_seq++,
          flags,
          step,
          probability,
          detector.average(),
          has_features ? quantized : nullptr,
          active_trace == TraceMode::FEATURES_PCM ? hop : nullptr,
      };
      size_t len = wake_format_trace_hop(trace_hop, trace_line, sizeof(trace_line));
      if (len > 0 && console_write_whole(trace_line, len, 12) == len) {
        ++trace_hops;
      } else {
        ++trace_dropped;
      }
    }

    if (test_mode.load()) {
      if (heard || now - score_at >= SCORE_US) {
        if (score >= 64) console_printf("slate.wake.score: %.2f\n", score / 255.0f);
        score = 0;
        score_at = now;
      }
    } else {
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
  if (buffer) return;
  stream_lock = xSemaphoreCreateMutex();
  buffer = xStreamBufferCreateWithCaps(BUFFER_SAMPLES * sizeof(int16_t), sizeof(int16_t),
                                       MALLOC_CAP_SPIRAM);
  if (!stream_lock || !buffer) {
    console_line("slate.wake.error: could not allocate stream buffer in PSRAM; wake word off");
    enabled.store(false);
    return;
  }
  if (!start_frontend()) {
    console_line("slate.wake.error: could not start the feature frontend; wake word off");
    enabled.store(false);
    return;
  }
  if (!start_model()) {
    FrontendFreeStateContents(&frontend);
    console_line("slate.wake.error: wake word off");
    enabled.store(false);
    return;
  }
  if (xTaskCreatePinnedToCoreWithCaps(run, "Wake", 12288, nullptr, 2, nullptr, 1,
                                      MALLOC_CAP_SPIRAM) != pdPASS) {
    console_line("slate.wake.error: could not start wake task; wake word off");
    interpreter = nullptr;
    enabled.store(false);
    return;
  }
  console_line("slate.wake: listening for hey slate on the device only; w toggles it, q toggles test mode, f/F streams features");
}

void wake_submit(const int16_t* stereo, size_t frames) {
  if (!feeding.load(std::memory_order_acquire) || !stream_lock || !buffer || !stereo || !frames) {
    return;
  }
  MicChannel channel = mic_channel();
  int16_t mono[MIC_FRAME_SAMPLES];
  if (frames > MIC_FRAME_SAMPLES) frames = MIC_FRAME_SAMPLES;
  xSemaphoreTake(stream_lock, portMAX_DELAY);
  if (!feeding.load()) {
    xSemaphoreGive(stream_lock);
    return;
  }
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
  bool full = xStreamBufferSend(buffer, mono, bytes, 0) != bytes;
  xSemaphoreGive(stream_lock);
  if (full) dropped.fetch_add(1);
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

void wake_toggle_trace(bool include_pcm) {
  if (!interpreter) {
    console_line("slate.wake: the model did not load, so trace stays off");
    return;
  }
  TraceMode target = include_pcm ? TraceMode::FEATURES_PCM : TraceMode::FEATURES;
  TraceMode current = TraceMode(requested_trace.load());
  TraceMode next = (current == target) ? TraceMode::OFF : target;
  requested_trace.store(uint8_t(next));
  trace_generation.fetch_add(1);
  const char* label = next == TraceMode::OFF            ? "off"
                      : next == TraceMode::FEATURES_PCM ? "features+pcm"
                                                        : "features";
  console_printf("slate.wake: trace %s\n", label);
}

float wake_noise_floor_db() { return ambient_floor_db.load(); }
