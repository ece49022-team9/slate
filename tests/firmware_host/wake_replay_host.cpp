#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <string>
#include <vector>

#include "frontend.h"
#include "frontend_util.h"
#include "tensorflow/lite/micro/micro_allocator.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/micro/micro_resource_variable.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "wake_logic.h"

namespace {

constexpr size_t VAR_ARENA_BYTES = 8192;
constexpr size_t TENSOR_ARENA_BYTES = 96 * 1024;

alignas(16) uint8_t var_arena[VAR_ARENA_BYTES];
alignas(16) uint8_t tensor_arena[TENSOR_ARENA_BYTES];
alignas(tflite::MicroInterpreter) uint8_t interp_storage[sizeof(tflite::MicroInterpreter)];

std::vector<uint8_t> model_storage;
FrontendState frontend;
bool frontend_ready = false;
unsigned current_step_ms = 10;
size_t current_hop_samples = WAKE_HOP_SAMPLES;
tflite::MicroInterpreter* interpreter = nullptr;
TfLiteTensor* input_tensor = nullptr;
TfLiteTensor* output_tensor = nullptr;
uint8_t model_stride = 0;
uint32_t loaded_crc = 0;
WakeSettings detector_settings = WAKE_DEFAULTS;
WakeDetector detector(WAKE_DEFAULTS);
uint8_t step_pos = 0;
bool was_speaking = false;

void destroy_interpreter() {
  if (interpreter) {
    interpreter->~MicroInterpreter();
    interpreter = nullptr;
  }
  input_tensor = nullptr;
  output_tensor = nullptr;
}

tflite::MicroMutableOpResolver<20>& op_resolver() {
  static tflite::MicroMutableOpResolver<20> resolver;
  static bool initialized = false;
  if (!initialized) {
    bool ok = resolver.AddCallOnce() == kTfLiteOk && resolver.AddVarHandle() == kTfLiteOk &&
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
    if (!ok) exit(3);
    initialized = true;
  }
  return resolver;
}

void ensure_frontend(unsigned step_ms = 10) {
  if (frontend_ready && current_step_ms == step_ms) {
    FrontendReset(&frontend);
    return;
  }
  if (frontend_ready) {
    FrontendFreeStateContents(&frontend);
    frontend_ready = false;
  }
  FrontendConfig cfg = {};
  cfg.window.size_ms = 30;
  cfg.window.step_size_ms = step_ms;
  cfg.filterbank.num_channels = WAKE_FEATURES;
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
  if (!FrontendPopulateState(&cfg, &frontend, 16000)) exit(3);
  frontend_ready = true;
  current_step_ms = step_ms;
  current_hop_samples = size_t(step_ms) * 16;
}

void reset_all() {
  if (!interpreter) exit(4);
  if (interpreter->Reset() != kTfLiteOk) exit(4);
  ensure_frontend(current_step_ms);
  detector = WakeDetector(detector_settings);
  detector.reset();
  step_pos = 0;
  was_speaking = false;
}

void cmd_load() {
  unsigned cutoff, window, warmup;
  if (scanf("%u %u %u", &cutoff, &window, &warmup) != 3) exit(2);
  int ch = getchar();
  while (ch == ' ' || ch == '\t') ch = getchar();
  std::string path;
  while (ch != EOF && ch != '\n' && ch != '\r') {
    path.push_back(char(ch));
    ch = getchar();
  }
  if (cutoff > 255 || window < 1 || window > WAKE_MAX_WINDOW || warmup > 255 || path.empty()) {
    printf("err invalid_params\n");
    return;
  }

  FILE* f = fopen(path.c_str(), "rb");
  if (!f) {
    printf("err open_failed\n");
    return;
  }
  if (fseek(f, 0, SEEK_END) != 0) {
    fclose(f);
    printf("err seek_failed\n");
    return;
  }
  long sz = ftell(f);
  if (sz <= 0 || fseek(f, 0, SEEK_SET) != 0) {
    fclose(f);
    printf("err empty_model\n");
    return;
  }
  const size_t model_bytes = static_cast<size_t>(sz);
  std::vector<uint8_t> next_model(model_bytes);
  if (fread(next_model.data(), 1, model_bytes, f) != model_bytes) {
    fclose(f);
    printf("err read_failed\n");
    return;
  }
  fclose(f);

  destroy_interpreter();
  model_storage.swap(next_model);
  memset(var_arena, 0, sizeof(var_arena));
  memset(tensor_arena, 0, sizeof(tensor_arena));

  const tflite::Model* model = tflite::GetModel(model_storage.data());
  if (!model || model->version() != TFLITE_SCHEMA_VERSION) {
    printf("err bad_schema\n");
    return;
  }
  tflite::MicroAllocator* allocator =
      tflite::MicroAllocator::Create(var_arena, sizeof(var_arena));
  tflite::MicroResourceVariables* resources =
      tflite::MicroResourceVariables::Create(allocator, 32);
  if (!allocator || !resources) {
    printf("err var_alloc_failed\n");
    return;
  }
  interpreter = new (interp_storage) tflite::MicroInterpreter(
      model, op_resolver(), tensor_arena, sizeof(tensor_arena), resources);
  if (interpreter->AllocateTensors() != kTfLiteOk) {
    destroy_interpreter();
    printf("err tensor_alloc_failed\n");
    return;
  }
  input_tensor = interpreter->input(0);
  output_tensor = interpreter->output(0);
  bool shape_ok = input_tensor && output_tensor && input_tensor->type == kTfLiteInt8 &&
                  input_tensor->dims->size == 3 && input_tensor->dims->data[0] == 1 &&
                  input_tensor->dims->data[1] >= 1 && input_tensor->dims->data[1] <= 32 &&
                  input_tensor->dims->data[2] == int(WAKE_FEATURES) &&
                  output_tensor->type == kTfLiteUInt8 && output_tensor->dims->size == 2 &&
                  output_tensor->dims->data[1] == 1;
  float scale = input_tensor ? input_tensor->params.scale : 0.0f;
  bool quant_ok = input_tensor && fabsf(scale - 26.0f / 256.0f) < 0.002f &&
                  input_tensor->params.zero_point == -128;
  if (!shape_ok || !quant_ok) {
    destroy_interpreter();
    printf("err bad_io_tensors\n");
    return;
  }

  model_stride = uint8_t(input_tensor->dims->data[1]);
  loaded_crc = wake_crc32(model_storage.data(), model_storage.size(), 0);
  detector_settings = {uint8_t(cutoff), uint8_t(window), uint8_t(warmup)};
  reset_all();
  printf("ok %08lx %zu %u %zu\n", static_cast<unsigned long>(loaded_crc), model_storage.size(),
         unsigned(model_stride), interpreter->arena_used_bytes());
}

void cmd_configure() {
  unsigned cutoff, window, warmup;
  if (scanf("%u %u %u", &cutoff, &window, &warmup) != 3) exit(2);
  if (cutoff > 255 || window < 1 || window > WAKE_MAX_WINDOW || warmup > 255) {
    printf("err invalid_params\n");
    return;
  }
  detector_settings = {uint8_t(cutoff), uint8_t(window), uint8_t(warmup)};
  reset_all();
  printf("ok\n");
}

void step_feature_row(bool valid, bool armed, bool speaking, const int8_t* row, bool& inferred,
                      uint8_t& prob, bool& heard) {
  inferred = false;
  prob = 0;
  heard = false;
  if (speaking) {
    was_speaking = true;
    detector.disarm(true);
    return;
  }
  if (was_speaking) {
    was_speaking = false;
    if (interpreter->Reset() != kTfLiteOk) exit(5);
    step_pos = 0;
  }
  if (!valid) return;
  memcpy(input_tensor->data.int8 + WAKE_FEATURES * step_pos, row, WAKE_FEATURES);
  inferred = ++step_pos >= model_stride;
  if (inferred) {
    step_pos = 0;
    if (interpreter->Invoke() != kTfLiteOk) exit(5);
    prob = output_tensor->data.uint8[0];
  }
  if (armed) {
    heard = detector.step(inferred, prob);
  } else {
    detector.disarm(false);
  }
}

void cmd_replay_features() {
  if (!interpreter) exit(4);
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  int8_t row[WAKE_FEATURES];
  for (unsigned i = 0; i < count; ++i) {
    unsigned valid, armed, speaking;
    if (scanf("%u %u %u", &valid, &armed, &speaking) != 3) exit(2);
    if (valid) {
      for (size_t k = 0; k < WAKE_FEATURES; ++k) {
        int v;
        if (scanf("%d", &v) != 1) exit(2);
        row[k] = int8_t(v);
      }
    }
    bool inferred, heard;
    uint8_t prob;
    step_feature_row(valid != 0, armed != 0, speaking != 0, row, inferred, prob, heard);
    printf("%u %d %u %u %d\n", unsigned(step_pos), inferred ? 1 : 0, unsigned(prob),
           unsigned(detector.average()), heard ? 1 : 0);
  }
}

void cmd_set_step_ms() {
  unsigned step_ms;
  if (scanf("%u", &step_ms) != 1 || (step_ms != 10 && step_ms != 20)) {
    printf("err bad_step_ms\n");
    return;
  }
  ensure_frontend(step_ms);
  if (interpreter) reset_all();
  printf("ok %u\n", step_ms);
}

void cmd_replay_pcm() {
  if (!interpreter) exit(4);
  unsigned count;
  if (scanf("%u", &count) != 1) exit(2);
  int16_t hop[320];
  int8_t quantized[WAKE_FEATURES];
  for (unsigned i = 0; i < count; ++i) {
    unsigned armed, speaking;
    if (scanf("%u %u", &armed, &speaking) != 2) exit(2);
    for (size_t s = 0; s < current_hop_samples; ++s) {
      int v;
      if (scanf("%d", &v) != 1) exit(2);
      hop[s] = int16_t(v);
    }
    bool valid = false;
    if (!speaking) {
      size_t used = 0;
      FrontendOutput feat = FrontendProcessSamples(&frontend, hop, current_hop_samples, &used);
      valid = feat.size == WAKE_FEATURES;
      if (valid) {
        for (size_t k = 0; k < WAKE_FEATURES; ++k) quantized[k] = wake_quantize(feat.values[k]);
      }
    }
    bool inferred, heard;
    uint8_t prob;
    step_feature_row(valid, armed != 0, speaking != 0, quantized, inferred, prob, heard);
    printf("%d %u %d %u %u %d", valid ? 1 : 0, unsigned(step_pos), inferred ? 1 : 0,
           unsigned(prob), unsigned(detector.average()), heard ? 1 : 0);
    if (valid) {
      for (size_t k = 0; k < WAKE_FEATURES; ++k) printf(" %d", int(quantized[k]));
    }
    printf("\n");
  }
}

void cmd_simulate_trace() {
  if (!interpreter) exit(4);
  unsigned long epoch;
  unsigned include_pcm, count;
  if (scanf("%lu %u %u", &epoch, &include_pcm, &count) != 3) exit(2);
  ensure_frontend(10);
  reset_all();
  printf("slate.wake.trace.begin: epoch=%lu model_crc=%08lx model_size=%zu stride=%u cutoff=%u "
         "window=%u warmup=%u pcm=%u\r\n",
         epoch, static_cast<unsigned long>(loaded_crc), model_storage.size(),
         unsigned(model_stride), unsigned(detector_settings.cutoff),
         unsigned(detector_settings.window), unsigned(detector_settings.warmup),
         include_pcm ? 1u : 0u);
  int16_t hop[WAKE_HOP_SAMPLES];
  int8_t quantized[WAKE_FEATURES];
  char line[WAKE_TRACE_LINE_MAX];
  for (unsigned seq = 0; seq < count; ++seq) {
    unsigned armed, speaking;
    if (scanf("%u %u", &armed, &speaking) != 2) exit(2);
    for (size_t s = 0; s < WAKE_HOP_SAMPLES; ++s) {
      int v;
      if (scanf("%d", &v) != 1) exit(2);
      hop[s] = int16_t(v);
    }
    bool valid = false;
    if (!speaking) {
      size_t used = 0;
      FrontendOutput feat = FrontendProcessSamples(&frontend, hop, WAKE_HOP_SAMPLES, &used);
      valid = feat.size == WAKE_FEATURES;
      if (valid) {
        for (size_t k = 0; k < WAKE_FEATURES; ++k) quantized[k] = wake_quantize(feat.values[k]);
      }
    }
    bool inferred, heard;
    uint8_t prob;
    step_feature_row(valid, armed != 0, speaking != 0, quantized, inferred, prob, heard);
    uint8_t flags = (valid ? WAKE_TRACE_VALID : 0) | (inferred ? WAKE_TRACE_INFERRED : 0) |
                    (heard ? WAKE_TRACE_HEARD : 0) | (armed ? WAKE_TRACE_ARMED : 0) |
                    (include_pcm ? WAKE_TRACE_PCM : 0) | (speaking ? WAKE_TRACE_SPEAKING : 0);
    WakeTraceHop trace_hop = {
        uint32_t(epoch),
        uint32_t(seq),
        flags,
        step_pos,
        prob,
        detector.average(),
        valid ? quantized : nullptr,
        include_pcm ? hop : nullptr,
    };
    size_t len = wake_format_trace_hop(trace_hop, line, sizeof(line));
    if (!len) exit(6);
    fwrite(line, 1, len, stdout);
  }
  printf("slate.wake.trace.end: epoch=%lu hops=%u dropped=0\r\n", epoch, count);
}

}

int main() {
  char cmd[64];
  while (scanf("%63s", cmd) == 1) {
    std::string name = cmd;
    if (name == "load") cmd_load();
    else if (name == "configure") cmd_configure();
    else if (name == "set_step_ms") cmd_set_step_ms();
    else if (name == "reset") {
      reset_all();
      printf("ok\n");
    } else if (name == "replay_features") cmd_replay_features();
    else if (name == "replay_pcm") cmd_replay_pcm();
    else if (name == "simulate_trace") cmd_simulate_trace();
    else return 2;
    printf("end\n");
    fflush(stdout);
  }
  return 0;
}
