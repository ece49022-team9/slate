#include <atomic>
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "slate_state.h"
#include "console.h"
#include "display.h"
#include "mic.h"
#include "perf.h"
#include "cloud.h"
#ifdef SLATE_WAKE
#include "wake.h"
#endif
#ifdef SLATE_HAPTICS
#include "haptics.h"
#endif

static void cue(TurnEvent event, const TurnOutput& out) {
#ifdef SLATE_HAPTICS
  if (out.actions & ACT_MUTE) haptics_cue(HapticCue::MUTE_ON);
  else if (out.actions & ACT_UNMUTE) haptics_cue(HapticCue::MUTE_OFF);
  else if (out.actions & ACT_APPROVE) haptics_cue(HapticCue::APPROVED);
  else if (out.actions & ACT_DECLINE) haptics_cue(HapticCue::DECLINED);
  else if (out.actions & ACT_APPROVE_READY) haptics_cue(HapticCue::APPROVE_READY);
  else if (event == TurnEvent::PRESS) haptics_cue(HapticCue::PRESS);
  else if (event == TurnEvent::HOLD) haptics_cue(HapticCue::HOLD);
  else if (event == TurnEvent::RELEASE) haptics_cue(HapticCue::RELEASE);
  else if (event == TurnEvent::ANNOUNCEMENT) haptics_cue(HapticCue::NOTIFICATION);
  else if (out.changed() && out.to == TurnState::ERROR) haptics_cue(HapticCue::FAILED);
#else
  (void)event;
  (void)out;
#endif
}

enum class Input : uint8_t { EVENT, LEVEL, FORCE };

struct ControlInput {
  Input kind;
  TurnEvent event;
  SlateState state;
  float level;
};

static QueueHandle_t inputs;
static TurnMachine machine;
static std::atomic<SlateState> current_state{IDLE};
static std::atomic<TurnState> turn_state{TurnState::IDLE};
static std::atomic<TurnOrigin> turn_origin{TurnOrigin::NONE};
static std::atomic<bool> armed{true};
static std::atomic<bool> preroll{false};
static std::atomic<bool> release_tail{false};
static std::atomic<bool> held{false};
static std::atomic<bool> heard{false};
static std::atomic<bool> muted{false};
static bool answering = false;
static std::atomic<uint32_t> dropped_levels{0};
static const char* names[] = {"IDLE", "LISTEN", "MUTE", "TRANSCRIBE", "RESPOND", "ERROR", "FOLLOW"};
static const char* origins[] = {"none", "wake", "button", "follow_up", "approval"};

static uint32_t now_ms() { return uint32_t(esp_timer_get_time() / 1000); }

static SlateState shown(const TurnMachine& turns) {
  if (turns.answer_window()) return SLATE_FOLLOW;
  switch (turns.state()) {
    case TurnState::LISTENING:
    case TurnState::LIVE:
      return SLATE_LISTEN;
    case TurnState::MUTED:
      return SLATE_MUTE;
    case TurnState::THINKING:
      return SLATE_TRANSCRIBE;
    case TurnState::SPEAKING:
      return SLATE_RESPOND;
    case TurnState::ERROR:
      return SLATE_ERROR;
    case TurnState::FOLLOW_UP:
      return SLATE_FOLLOW;
    default:
      return IDLE;
  }
}

static bool send(const ControlInput& input) {
  if (!inputs || xQueueSend(inputs, &input, 0) != pdTRUE) {
    if (input.kind == Input::LEVEL) {
      dropped_levels.fetch_add(1);
    } else {
      console_printf("slate.turn.error: control queue full; dropped %s\n",
                     input.kind == Input::EVENT ? turn_event_name(input.event) : "a state request");
    }
    return false;
  }
  return true;
}

bool slate_event(TurnEvent event) { return send({Input::EVENT, event, IDLE, 0.0f}); }

void slate_audio_level(float level_db) { send({Input::LEVEL, TurnEvent::COUNT, IDLE, level_db}); }

bool slate_request_state(SlateState state) {
  if (state > SLATE_FOLLOW) {
    ESP_LOGW("slate.state", "Rejected invalid state %u", static_cast<unsigned>(state));
    return false;
  }
  return send({Input::FORCE, TurnEvent::COUNT, state, 0.0f});
}

bool slate_request_state_unless_muted(SlateState state) {
  if (state == SLATE_ERROR) return slate_event(TurnEvent::FAILED);
  return slate_request_state(state);
}

SlateState slate_get_state() { return current_state.load(); }
TurnState slate_turn_state() { return turn_state.load(); }
TurnOrigin slate_turn_origin() { return turn_origin.load(); }
bool slate_wake_armed() { return armed.load(); }
bool slate_turn_held() { return held.load(); }
bool slate_turn_heard() { return heard.load(); }
bool slate_turn_muted() { return muted.load(); }
bool slate_take_preroll() { return preroll.exchange(false); }
bool slate_take_release_tail() { return release_tail.exchange(false); }

static void apply_state(SlateState state) {
  display_set_state(state);
  bool talking = state == SLATE_LISTEN || state == SLATE_TRANSCRIBE || state == SLATE_RESPOND;
  mic_set_state(cloud_live() && talking ? SLATE_LISTEN : state);
  current_state.store(state);
  cloud_state(state);
  ESP_LOGI("slate.state", "%s", names[state]);
}

static void act(const TurnOutput& out, uint32_t listen_at) {
  if (out.actions & ACT_STOP_SPEECH) cloud_stop_speech();
  if (out.actions & ACT_RELEASE_TAIL) release_tail.store(true);
  turn_state.store(machine.state());
  turn_origin.store(machine.origin());
  armed.store(machine.wake_armed());
  held.store(machine.held());
  heard.store(machine.heard_speech());
  muted.store(machine.muted());
  if (out.changed()) {
    console_printf("slate.turn: %s -> %s origin=%s\n", turn_state_name(out.from),
                   turn_state_name(out.to), origins[uint8_t(machine.origin())]);
    if (out.from == TurnState::LISTENING && out.to == TurnState::THINKING &&
        machine.origin() == TurnOrigin::WAKE) {
      console_printf("slate.wake: request ended after %.1f s\n",
                     float(now_ms() - listen_at) / 1000.0f);
    }
#ifdef SLATE_WAKE
    if (out.to == TurnState::LISTENING || out.to == TurnState::FOLLOW_UP) {
      machine.seed_floor(wake_noise_floor_db());
    }
#endif
    if (out.to == TurnState::FOLLOW_UP) {
      display_set_follow(machine.window_ends_ms() - now_ms() - TURN_DEFAULTS.guard_ms);
    }
  }
  if (machine.answer_window() != answering) {
    answering = machine.answer_window();
    display_set_approval_voice(answering);
  }
  SlateState next = shown(machine);
  if (next != current_state.load()) apply_state(next);
  if (out.actions & ACT_SEND_PREROLL) preroll.store(true);
  if (out.actions & ACT_APPROVE_READY) {
    display_set_hint(DisplayHint::RELEASE_TO_APPROVE);
    console_line("slate.approval: ring full; release now to approve");
  }
  if (out.actions & ACT_APPROVE) cloud_answer_approval(true);
  if (out.actions & ACT_DECLINE) {
    cloud_answer_approval(false);
    display_set_hint(DisplayHint::NOT_APPROVED);
  }
  if (out.actions & ACT_HANG_UP) cloud_hang_up();
  if (out.actions & ACT_HINT) {
    display_set_hint(machine.muted() ? DisplayHint::DOUBLE_TO_UNMUTE : DisplayHint::HOLD_TO_TALK);
  }
  if (out.actions & ACT_OFFLINE) display_set_hint(DisplayHint::OFFLINE);
}

static void control_task(void*) {
  ControlInput input;
  uint32_t listen_at = now_ms();
  uint32_t reported_drops_ms = 0;
  perf_stack(PerfTask::CONTROL);
  for (;;) {
    bool got = xQueueReceive(inputs, &input, pdMS_TO_TICKS(20)) == pdTRUE;
    uint32_t now = now_ms();
    TurnOutput out;
    if (!got) {
      out = machine.tick(now);
    } else if (input.kind == Input::EVENT) {
      if (input.event != TurnEvent::COUNT) {
        console_printf("slate.turn.event: %s in %s\n", turn_event_name(input.event),
                       turn_state_name(machine.state()));
      }
      out = machine.event(input.event, now);
    } else if (input.kind == Input::LEVEL) {
      out = machine.audio(input.level, now);
      if (!out.changed()) out = machine.tick(now);
    } else {
      static const TurnState forced[] = {TurnState::IDLE,     TurnState::LISTENING,
                                         TurnState::MUTED,    TurnState::THINKING,
                                         TurnState::SPEAKING, TurnState::ERROR,
                                         TurnState::FOLLOW_UP};
      out = machine.force(forced[input.state], now);
    }
    act(out, listen_at);
    cue(got && input.kind == Input::EVENT ? input.event : TurnEvent::COUNT, out);
    if (out.changed() && out.to == TurnState::LISTENING) listen_at = now;
    uint32_t drops = dropped_levels.load();
    if (drops && now - reported_drops_ms >= 5000) {
      console_printf("slate.turn.error: dropped %lu mic levels\n", static_cast<unsigned long>(drops));
      dropped_levels.store(0);
      reported_drops_ms = now;
    }
    perf_stack(PerfTask::CONTROL);
  }
}

void slate_start() {
  configASSERT(!inputs);
  inputs = xQueueCreate(64, sizeof(ControlInput));
  configASSERT(inputs);
  apply_state(IDLE);
  BaseType_t created = xTaskCreate(control_task, "Control", 4096, nullptr, 4, nullptr);
  configASSERT(created == pdPASS);
}
