#include <atomic>
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "slate_state.h"
#include "display.h"
#include "mic.h"
#include "perf.h"
#include "cloud.h"

struct StateRequest {
  SlateState state;
  bool any;
  SlateState from;
  bool remote;
  bool keep_mute;
};

static QueueHandle_t state_queue;
static std::atomic<SlateState> current_state{IDLE};
static const char* names[] = {"IDLE", "LISTEN", "MUTE", "TRANSCRIBE", "RESPOND", "ERROR"};

static bool queue_request(const StateRequest& request) {
  if (request.state > SLATE_ERROR) {
    ESP_LOGW("slate.state", "Rejected invalid state %u", static_cast<unsigned>(request.state));
    return false;
  }
  if (!state_queue || xQueueSend(state_queue, &request, 0) != pdTRUE) {
    ESP_LOGE("slate.state", "Could not queue %s", names[request.state]);
    return false;
  }
  return true;
}

bool slate_request_state(SlateState state) {
  return queue_request({state, true, IDLE, false, false});
}

bool slate_request_state_from(SlateState from, SlateState state) {
  return queue_request({state, false, from, false, false});
}

bool slate_request_remote_state(SlateState state) {
  return queue_request({state, true, IDLE, true, true});
}

bool slate_request_state_unless_muted(SlateState state) {
  return queue_request({state, true, IDLE, false, true});
}

SlateState slate_get_state() { return current_state.load(); }

static void apply_state(SlateState state) {
  display_set_state(state);
  bool talking = state == SLATE_LISTEN || state == SLATE_TRANSCRIBE || state == SLATE_RESPOND;
  mic_set_state(cloud_live() && talking ? SLATE_LISTEN : state);
  current_state.store(state);
  cloud_state(state);
  ESP_LOGI("slate.state", "%s", names[state]);
}

static void control_task(void*) {
  StateRequest request;
  perf_stack(PerfTask::CONTROL);
  for (;;) {
    if (xQueueReceive(state_queue, &request, portMAX_DELAY) != pdTRUE) continue;
    SlateState now = current_state.load();
    if ((request.keep_mute && now == SLATE_MUTE) ||
        (request.remote && request.state == SLATE_LISTEN)) {
      if (request.state != now) {
        ESP_LOGW("slate.state", "Kept %s; the cloud cannot request %s", names[now],
                 names[request.state]);
      }
    } else if (request.state != now && (request.any || request.from == now)) {
      apply_state(request.state);
    }
    perf_stack(PerfTask::CONTROL);
  }
}

void slate_start() {
  configASSERT(!state_queue);
  state_queue = xQueueCreate(8, sizeof(StateRequest));
  configASSERT(state_queue);
  apply_state(IDLE);
  BaseType_t created = xTaskCreate(control_task, "Control", 4096, nullptr, 4, nullptr);
  configASSERT(created == pdPASS);
}
