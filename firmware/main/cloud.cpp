#include <Arduino.h>
#include <ArduinoJson.h>
#include <Network.h>
#include <Preferences.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <algorithm>
#include <atomic>
#include <time.h>
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/queue.h"
#include "cloud.h"
#include "ble_setup.h"
#include "cloud_ca.h"
#include "device_command.h"
#include "display.h"
#ifdef SLATE_TFT
#include "card_parse.h"
#include "display_card.h"
#endif
#include "mic.h"
#include "perf.h"
#include "speaker.h"
#ifdef SLATE_BOARD_S3
#include <opus.h>
#endif

struct CloudEvent {
  SlateState state;
  bool toggle_live;
  uint8_t answer;
  uint16_t bytes;
  uint8_t audio[MIC_FRAME_SAMPLES * sizeof(int16_t)];
};

struct Provision {
  char line[768];
};

class CloudSocket : public WebSocketsClient {
 public:
  void poll() {
    unsigned long previous_failure = _lastConnectionFail;
    bool was_disconnected = _client.status == WSC_NOT_CONNECTED;
    WebSocketsClient::loop();
    if (was_disconnected && _lastConnectionFail && _lastConnectionFail != previous_failure) {
      uint8_t reason[] = "transport connect failed";
      runCbEvent(WStype_DISCONNECTED, reason, sizeof(reason) - 1);
    }
    if (_client.isSSL && _client.tcp && _client.tcp->connected() && !tls_reported) {
      Serial.println("slate.cloud: TLS verified");
      tls_reported = true;
    }
    if (!_client.tcp || !_client.tcp->connected()) tls_reported = false;
  }
 private:
  bool tls_reported = false;
};

static CloudSocket socket;
static Preferences preferences;
static bool preferences_open;
static QueueHandle_t events, provisions;
static std::atomic<bool> ready{false};
static std::atomic<bool> network_up{false};
static std::atomic<bool> use_ethernet{false};
static esp_eth_handle_t ethernet;
static esp_netif_t* ethernet_netif;
static bool ethernet_started = false;
static String mode, ssid, password, url, token;
static String saved_mode, saved_ssid, saved_password;
static unsigned long join_deadline;
static constexpr unsigned long JOIN_MS = 20000;
static std::atomic<uint32_t> wifi_heard_at{0};
static constexpr unsigned long REJOIN_FIRST_MS = 15000;
static constexpr unsigned long REJOIN_LONGEST_MS = 30000;
static unsigned long rejoin_wait = REJOIN_FIRST_MS;
#ifdef SLATE_MULTI_WIFI
static constexpr int KNOWN_NETWORKS = 4;
static String known_ssids[KNOWN_NETWORKS], known_passwords[KNOWN_NETWORKS];
static int last_rejoin = -1;
#endif
static bool configured, connected, active_turn, replying;
static std::atomic<bool> recording{false};
static bool net_saved, cloud_saved;
static String turn_id;
static std::atomic<bool> live{false};
static std::atomic<bool> provisioned{false};
static unsigned long retry_ms = 1000;
static unsigned long finish_at, error_at, turn_heard_at, end_at;
static size_t reply_bytes;
static constexpr unsigned long TURN_SILENCE_MS = 120000;
static constexpr unsigned long END_TAIL_MS = 50;
static constexpr unsigned long DRAIN_LIMIT_MS = 10000;
static constexpr size_t DELIVERY_ID_MAX = 64;
static constexpr size_t PLAYED_MEMORY = 16;
static constexpr size_t DELIVERIES = 4;

struct Delivery {
  char id[DELIVERY_ID_MAX + 1];
  uint32_t end;
  bool sealed;
  uint32_t reached_at;
  uint32_t lost_start;
};

static char played_ids[PLAYED_MEMORY][DELIVERY_ID_MAX + 1];
static size_t played_next;
static Delivery deliveries[DELIVERIES];
static size_t delivery_count;
static bool repeating;
static bool text_shown;
static constexpr size_t INTERRUPTED_MEMORY = 8;
static String interrupted_turns[INTERRUPTED_MEMORY];
static size_t interrupted_next;
static uint32_t mic_sent_at;
static constexpr size_t APPROVAL_ID_MAX = 64;

struct Approval {
  bool pending;
  char run_id[APPROVAL_ID_MAX + 1];
  char request_id[APPROVAL_ID_MAX + 1];
  char turn_id[APPROVAL_ID_MAX + 1];
};

static Approval approval;
static std::atomic<bool> approval_open{false};
static constexpr uint32_t MIC_LIVE_MS = 250;

static void send_json(JsonDocument& document) {
  String json;
  serializeJson(document, json);
  if (!socket.sendTXT(json)) Serial.println("slate.cloud: text send failed");
}

static void send_type(const char* type) {
  JsonDocument document;
  document["type"] = type;
  send_json(document);
}

static void send_turn(const char* type) {
  JsonDocument document;
  document["type"] = type;
  document["turn_id"] = turn_id;
  send_json(document);
}

static bool played_before(const char* id) {
  for (const char* played : played_ids) {
    if (!strcmp(played, id)) return true;
  }
  return false;
}

static void send_played(const char* id) {
  if (!connected) {
    Serial.printf("slate.delivery: played %s while offline; the cloud will resend it\n", id);
    return;
  }
  JsonDocument document;
  document["type"] = "played";
  document["delivery_id"] = id;
  send_json(document);
  Serial.printf("slate.delivery: played %s\n", id);
}

static void remember_played(const char* id) {
  if (!played_before(id)) {
    strncpy(played_ids[played_next], id, DELIVERY_ID_MAX);
    played_ids[played_next][DELIVERY_ID_MAX] = 0;
    played_next = (played_next + 1) % PLAYED_MEMORY;
  }
  send_played(id);
}

static void seal_delivery() {
  if (delivery_count && !deliveries[delivery_count - 1].sealed) {
    deliveries[delivery_count - 1].end = speaker_queued();
    deliveries[delivery_count - 1].sealed = true;
  }
}

static void confirm_deliveries(bool flushing) {
  size_t kept = 0;
  uint32_t played = speaker_played();
  for (size_t i = 0; i < delivery_count; ++i) {
    Delivery& delivery = deliveries[i];
    bool reached = delivery.sealed && int32_t(played - delivery.end) >= 0;
    if (reached && !delivery.reached_at) delivery.reached_at = millis() | 1;
    bool done = reached && (flushing || int32_t(millis() - delivery.reached_at) >=
                                            int32_t(SPEAKER_TAIL_MS));
    if (done && speaker_lost() != delivery.lost_start) {
      Serial.printf("slate.delivery: %s lost audio on the way to the speaker\n", delivery.id);
    } else if (done) {
      remember_played(delivery.id);
    } else if (flushing) {
      Serial.printf("slate.delivery: %s stopped before it finished playing\n", delivery.id);
    } else {
      deliveries[kept++] = delivery;
    }
  }
  delivery_count = kept;
}

static void abandon_delivery();

static void flush_speech() {
  abandon_delivery();
  speaker_flush();
  confirm_deliveries(true);
}

static void abandon_delivery() {
  if (delivery_count && !deliveries[delivery_count - 1].sealed) {
    Serial.printf("slate.delivery: %s ended before all of its audio arrived\n",
                  deliveries[delivery_count - 1].id);
    --delivery_count;
  }
  repeating = false;
}

static void begin_delivery(JsonVariantConst value, bool final) {
  if (value.isNull() && final) return;
  if (value.isNull()) {
    seal_delivery();
    repeating = false;
    return;
  }
  const char* id = value.is<const char*>() ? value.as<const char*>() : "";
  if (!*id || strlen(id) > DELIVERY_ID_MAX) {
    Serial.println("slate.delivery: ignored an invalid delivery id");
    return;
  }
  if (delivery_count && !deliveries[delivery_count - 1].sealed &&
      !strcmp(deliveries[delivery_count - 1].id, id)) {
    return;
  }
  if (repeating && played_before(id)) return;
  seal_delivery();
  repeating = played_before(id);
  if (repeating) {
    Serial.printf("slate.delivery: %s already played; not playing it again\n", id);
    send_played(id);
    return;
  }
  if (delivery_count == DELIVERIES) {
    Serial.printf("slate.delivery: too many items in flight; %s will not be confirmed\n",
                  deliveries[0].id);
    memmove(deliveries, deliveries + 1, sizeof(Delivery) * (DELIVERIES - 1));
    --delivery_count;
  }
  Delivery& delivery = deliveries[delivery_count++];
  strncpy(delivery.id, id, DELIVERY_ID_MAX);
  delivery.id[DELIVERY_ID_MAX] = 0;
  delivery.end = 0;
  delivery.sealed = false;
  delivery.reached_at = 0;
  delivery.lost_start = speaker_lost();
}

static TurnOutcome parse_outcome(const char* kind) {
  if (!strcmp(kind, "completed")) return TurnOutcome::COMPLETED;
  if (!strcmp(kind, "unsuccessful")) return TurnOutcome::UNSUCCESSFUL;
  if (!strcmp(kind, "unable_to_continue")) return TurnOutcome::UNABLE_TO_CONTINUE;
  if (!strcmp(kind, "interrupted")) return TurnOutcome::INTERRUPTED;
  return TurnOutcome::NONE;
}

static void latch_outcome(TurnOutcome outcome, const char* turn, const char* why) {
  display_set_outcome(outcome);
  Serial.printf("slate.outcome: %s %s%s%s\n",
                outcome == TurnOutcome::COMPLETED ? "completed"
                : outcome == TurnOutcome::UNSUCCESSFUL ? "unsuccessful"
                : outcome == TurnOutcome::UNABLE_TO_CONTINUE ? "unable_to_continue"
                                                             : "interrupted",
                turn, *why ? " " : "", why);
}

static bool was_interrupted(const char* turn) {
  for (const String& interrupted : interrupted_turns) {
    if (interrupted.length() && interrupted == turn) return true;
  }
  return false;
}

static void interrupt_turn(const char* why) {
  if (!active_turn || !turn_id.length()) return;
  interrupted_turns[interrupted_next] = turn_id;
  interrupted_next = (interrupted_next + 1) % INTERRUPTED_MEMORY;
  latch_outcome(TurnOutcome::INTERRUPTED, turn_id.c_str(), why);
}

static bool screen_field(JsonVariantConst value, size_t limit) {
  if (value.isNull()) return true;
  if (!value.is<const char*>()) return false;
  JsonString text = value.as<JsonString>();
  if (text.size() > limit) return false;
  for (size_t i = 0; i < text.size(); ++i) {
    if (text.c_str()[i] < 32 || text.c_str()[i] > 126) return false;
  }
  return true;
}

static void receive_outcome(JsonDocument& document) {
  const char* turn = document["turn_id"] | "";
  const char* kind = document["kind"] | "";
  TurnOutcome outcome = parse_outcome(kind);
  bool fields = screen_field(document["label"], 24) && screen_field(document["title"], 40) &&
                screen_field(document["detail"], 96) && screen_field(document["footer"], 32) &&
                (document["verified"].isNull() || document["verified"].is<bool>());
  if (outcome == TurnOutcome::NONE || !*turn || !fields) {
    Serial.printf("slate.outcome: ignored kind=%s turn=%s\n", kind, turn);
  } else if ((active_turn && turn_id != turn) ||
             (!active_turn && slate_get_state() == SLATE_LISTEN)) {
    Serial.printf("slate.outcome: ignored %s for another turn\n", kind);
  } else if (was_interrupted(turn) && outcome != TurnOutcome::INTERRUPTED) {
    Serial.printf("slate.outcome: ignored %s for interrupted turn %s\n", kind, turn);
  } else {
#ifdef SLATE_TFT
    DisplayOutcomeText text{};
    strncpy(text.label, document["label"] | "", sizeof(text.label) - 1);
    strncpy(text.title, document["title"] | "", sizeof(text.title) - 1);
    strncpy(text.detail, document["detail"] | "", sizeof(text.detail) - 1);
    strncpy(text.footer, document["footer"] | "", sizeof(text.footer) - 1);
    text.verified = document["verified"] | false;
    display_set_outcome_text(text);
#endif
    latch_outcome(outcome, turn, "");
  }
}

static void show_detail(JsonDocument& document) {
  if (text_shown) return;
  char detail[SCREEN_TEXT_MAX + 1] = {};
  JsonVariantConst given = document["detail"];
  bool valid = false;
  if (given.is<const char*>()) {
    JsonString text = given.as<JsonString>();
    valid = text.size() <= SCREEN_TEXT_MAX && text.size() == strlen(text.c_str());
    for (size_t i = 0; valid && i < text.size(); ++i) {
      valid = text.c_str()[i] >= 32 && text.c_str()[i] <= 126;
    }
    if (valid) strcpy(detail, text.c_str());
    else Serial.println("slate.display: ignored an invalid reply detail");
  }
  if (!valid) device_screen_detail(document["text"] | "", detail, sizeof(detail));
  if (!*detail) return;
  display_set_text(detail);
  Serial.printf("slate.display.detail: %s\n", detail);
}

static bool approval_field(JsonVariantConst value, char* out) {
  if (!value.is<const char*>()) return false;
  JsonString text = value.as<JsonString>();
  if (!text.size() || text.size() > APPROVAL_ID_MAX) return false;
  for (size_t i = 0; i < text.size(); ++i) {
    if (text.c_str()[i] < 33 || text.c_str()[i] > 126) return false;
  }
  memcpy(out, text.c_str(), text.size());
  out[text.size()] = 0;
  return true;
}

static void close_approval(const char* why) {
  if (!approval.pending) return;
  Serial.printf("slate.approval: %s %s\n", why, approval.request_id);
  approval.pending = false;
  approval_open.store(false);
  display_set_approval(false);
}

static void open_approval(JsonDocument& document) {
  Approval next = {};
  if (!approval_field(document["run_id"], next.run_id) ||
      !approval_field(document["request_id"], next.request_id)) {
    Serial.println("slate.approval: ignored a malformed approval request");
    return;
  }
  strncpy(next.turn_id, (document["turn_id"] | ""), APPROVAL_ID_MAX);
  next.pending = true;
  close_approval("replaced");
  approval = next;
  approval_open.store(true);
  display_set_approval(true);
  char shown[SCREEN_TEXT_MAX + 1] = {};
  device_screen_detail(document["command"] | "", shown, sizeof(shown));
  if (*shown) display_set_text(shown);
  Serial.printf("slate.approval: pending %s until answered or cleared: %s\n",
                approval.request_id, shown);
}

static void receive_approval_moot(JsonDocument& document) {
  const char* request = document["request_id"] | "";
  char note[SCREEN_TEXT_MAX + 1] = {};
  device_screen_detail(document["message"] | "That answer no longer applies.", note,
                       sizeof(note));
  if (approval.pending && !strcmp(request, approval.request_id)) close_approval("moot");
  if (*note) display_set_text(note);
  Serial.printf("slate.approval: moot %s: %s\n", request, note);
}

static void receive_approval_cleared(JsonDocument& document) {
  const char* request = document["request_id"] | "";
  if (!approval.pending || strcmp(request, approval.request_id)) {
    Serial.printf("slate.approval: ignored a clear for %s\n", request);
    return;
  }
  close_approval("cleared by the cloud");
}

static void answer_approval(bool approve) {
  if (!approval.pending) {
    Serial.println("slate.approval: nothing is waiting for approval");
    return;
  }
  if (!connected) {
    Serial.println("slate.approval: offline; the answer was not sent");
    return;
  }
  JsonDocument document;
  document["type"] = "approve";
  document["run_id"] = approval.run_id;
  document["request_id"] = approval.request_id;
  document["choice"] = approve ? "once" : "deny";
  if (approval.turn_id[0]) document["turn_id"] = approval.turn_id;
  send_json(document);
  close_approval(approve ? "approved" : "declined");
}

static void begin_turn() {
  char id[17];
  snprintf(id, sizeof(id), "%08lx%08lx", static_cast<unsigned long>(esp_random()),
           static_cast<unsigned long>(esp_random()));
  finish_at = error_at = end_at = 0;
  reply_bytes = 0;
  close_approval("superseded by a new turn");
  flush_speech();
  turn_id = id;
  active_turn = recording = true;
  replying = text_shown = false;
  turn_heard_at = millis();
  send_turn("start");
}

static void drop_turn() {
  abandon_delivery();
  active_turn = recording = false;
  replying = false;
  turn_id = "";
  finish_at = end_at = 0;
  reply_bytes = 0;
}

static void finish_reply() {
  Serial.printf("slate.reply.audio: %u bytes\n", unsigned(reply_bytes));
  seal_delivery();
  repeating = false;
  drop_turn();
  slate_request_state_from(SLATE_RESPOND, IDLE);
  slate_request_state_from(SLATE_TRANSCRIBE, IDLE);
}

#ifdef SLATE_TFT
static void screen_line(const char* text, bool tail, char* out, size_t size) {
  size_t length = strlen(text);
  size_t start = tail && length >= size ? length - (size - 1) : 0;
  size_t used = 0;
  for (size_t i = start; text[i] && used + 1 < size; ++i) {
    if (text[i] >= 32 && text[i] <= 126) out[used++] = text[i];
  }
  out[used] = 0;
}

static void receive_glance(JsonDocument& document, size_t length) {
  GlanceUpdate update;
  char why[64] = "frame is over 1 KB";
  if (length > CARD_FRAME_LIMIT || !glance_parse(document.as<JsonVariantConst>(), update, why,
                                                 sizeof(why))) {
    Serial.printf("slate.display: dropped a glance: %s\n", why);
    return;
  }
  const char* current = getenv("TZ");
  if (update.tz[0] && (!current || strcmp(current, update.tz))) {
    setenv("TZ", update.tz, 1);
    tzset();
  }
  display_set_glance(update.glance, update.ttl_s);
  Serial.println("slate.display: glance");
}

static void receive_card(JsonDocument& document, size_t length, const char* incoming_turn) {
  if (!active_turn || !turn_id.length() || turn_id != incoming_turn) {
    Serial.printf("slate.display: dropped a card for another turn %s\n", incoming_turn);
    return;
  }
  DisplayCard card;
  char why[64] = "frame is over 1 KB";
  CardVerdict verdict = length > CARD_FRAME_LIMIT
                            ? CardVerdict::REJECT
                            : card_parse(document.as<JsonVariantConst>(), card, why, sizeof(why));
  if (verdict == CardVerdict::REJECT) {
    Serial.printf("slate.display: dropped a %s card: %s\n", document["kind"] | "?", why);
  } else if (verdict == CardVerdict::CANCEL_TIMER) {
    display_cancel_timer();
    Serial.println("slate.display: timer cancelled");
  } else {
    display_set_card(card);
    text_shown = true;
    Serial.printf("slate.display: card %s\n", document["kind"] | "");
  }
}

static void show_transcript(JsonDocument& document) {
  char line[65];
  screen_line(document["text"] | "", true, line, sizeof(line));
  if (document["final"] | false) {
    display_set_live("");
    display_set_asked(line);
  } else {
    display_set_live(line);
  }
}

static void show_tool(JsonDocument& document) {
  char label[33];
  if (label_parse(document["label"], 32, label, sizeof(label))) display_set_live(label);
}
#endif

static void receive_text(uint8_t* payload, size_t length) {
  if (length > 8192) {
    Serial.println("slate.cloud.error: text frame too large");
    return;
  }
  JsonDocument document;
  if (deserializeJson(document, payload, length)) {
    Serial.println("slate.cloud.error: invalid JSON");
    return;
  }
  const char* type = document["type"] | "";
  if (!strcmp(type, "command")) {
    JsonDocument receipt;
    const char* current = active_turn && !live.load() ? turn_id.c_str() : "";
    CommandError error =
        device_cloud_command(receipt, document.as<JsonVariantConst>(), current);
    send_json(receipt);
    device_print_receipt(receipt);
    if (error == CommandError::NONE) {
      turn_heard_at = millis();
      text_shown |= !strcmp(document["operation"] | "", "show_text");
    }
    return;
  }
  if (!strcmp(type, "outcome")) {
    receive_outcome(document);
    return;
  }
  if (!strcmp(type, "approval_cleared")) {
    receive_approval_cleared(document);
    return;
  }
  if (!strcmp(type, "approval_moot")) {
    receive_approval_moot(document);
    return;
  }
  if (!strcmp(type, "live")) {
    const char* state = document["state"] | "";
    if (!strcmp(state, "started")) {
      Serial.printf("slate.live: started %s\n", document["call_id"] | "");
    } else if (!strcmp(state, "ended")) {
      String line = "slate.live: ended " + String(document["seconds"] | 0.0) + "s";
      const char* error = document["error"] | "";
      if (*error) line += " error=" + String(error);
      Serial.println(line);
      if (live.exchange(false)) slate_request_remote_state(IDLE);
    }
    return;
  }
  if (!strcmp(type, "heard") || !strcmp(type, "said")) {
    Serial.printf("slate.live.%s: %s\n", type, document["text"] | "");
    return;
  }
  if (live.load()) {
    if (!strcmp(type, "error")) {
      Serial.printf("slate.cloud.error: %s\n", document["message"] | "unknown error");
      return;
    }
    if (!strcmp(type, "reply") || !strcmp(type, "transcript") ||
        !strcmp(type, "turn") || !strcmp(type, "cancelled")) return;
  }
  const char* incoming_turn = document["turn_id"] | "";
  if (!strcmp(type, "turn")) return;
#ifdef SLATE_TFT
  if (!strcmp(type, "glance")) {
    receive_glance(document, length);
    return;
  }
#endif
  bool announcement = (document["announcement"] | false) || (document["replay"] | false);
  bool global_error = !strcmp(type, "error") && !incoming_turn[0];
  SlateState now = slate_get_state();
  if (announcement && !active_turn && !live.load() && (now == IDLE || now == SLATE_MUTE) &&
      incoming_turn[0]) {
    active_turn = true;
    turn_id = incoming_turn;
    text_shown = false;
    display_set_outcome(TurnOutcome::NONE);
#ifdef SLATE_TFT
    display_clear();
#endif
  }
#ifdef SLATE_TFT
  if (!strcmp(type, "card")) {
    receive_card(document, length, incoming_turn);
    return;
  }
#endif
  if (!live.load() && !global_error && (!active_turn || turn_id != incoming_turn)) {
    Serial.printf("slate.cloud: ignored %s for another turn\n", type);
    return;
  }
  turn_heard_at = millis();
  if (!strcmp(type, "transcript")) {
    if (document["final"] | false) Serial.printf("slate.transcript: %s\n", document["text"] | "");
#ifdef SLATE_TFT
    show_transcript(document);
#endif
  } else if (!strcmp(type, "reply")) {
    begin_delivery(document["delivery_id"], document["final"] | false);
    active_turn = true;
    if (!repeating) {
      replying = true;
      slate_request_remote_state(SLATE_RESPOND);
    }
    if (document["final"] | false) {
      Serial.printf("slate.reply: %s\n", document["text"] | "");
      if (!repeating) show_detail(document);
      finish_at = millis() + 1000;
    }
  } else if (!strcmp(type, "tool")) {
    Serial.printf("slate.cloud.tool: %s\n", document["tool"] | "");
#ifdef SLATE_TFT
    show_tool(document);
#endif
  } else if (!strcmp(type, "approval")) {
    Serial.println("slate.cloud.approval: requested");
    open_approval(document);
  } else if (!strcmp(type, "error")) {
    Serial.printf("slate.cloud.error: %s\n", document["message"] | "unknown error");
    if (active_turn && turn_id.length() && turn_id == incoming_turn) {
      latch_outcome(TurnOutcome::UNSUCCESSFUL, turn_id.c_str(), "error");
    }
    drop_turn();
    slate_request_remote_state(SLATE_ERROR);
    error_at = millis() + 1000;
  } else if (!strcmp(type, "cancelled")) {
    const char* message = document["message"] | "";
    if (*message) Serial.printf("slate.cloud: cancelled %s\n", message);
    drop_turn();
    flush_speech();
    slate_request_remote_state(IDLE);
  }
}

static void note_reply_audio() {
  static uint32_t last_audio;
  if (millis() - last_audio > 700) Serial.println("slate.speaker: reply audio");
  last_audio = millis();
}

static void socket_event(WStype_t type, uint8_t* payload, size_t length) {
  if (type == WStype_CONNECTED) {
    connected = true;
    ready.store(true);
    retry_ms = 1000;
    socket.setReconnectInterval(retry_ms);
    Serial.println("slate.cloud: connected");
    JsonDocument hello;
    hello["type"] = "hello";
    hello["mcu"] = BOARD_MCU;
    hello["rate"] = MIC_SAMPLE_HZ;
    hello["speaker_rate"] = SPEAKER_RATE;
    hello["speaker_buffer_ms"] = speaker_buffer_ms();
#ifdef SLATE_BOARD_S3
    hello["codec"] = "opus";
#endif
    send_json(hello);
    if (slate_get_state() == SLATE_LISTEN) begin_turn();
  } else if (type == WStype_DISCONNECTED) {
    ready.store(false);
    bool interrupted = active_turn || live.load();
    if (live.exchange(false)) Serial.println("slate.live: ended disconnected");
    connected = false;
    interrupt_turn("cloud link lost");
    flush_speech();
    drop_turn();
    Serial.printf("slate.cloud: disconnected %.*s\n", int(length), payload ? reinterpret_cast<char*>(payload) : "");
    socket.setReconnectInterval(retry_ms);
    retry_ms = min(retry_ms * 2, 30000UL);
    if (interrupted) slate_request_remote_state(IDLE);
  } else if (type == WStype_TEXT) {
    receive_text(payload, length);
  } else if (type == WStype_BIN) {
    if (live.load()) {
      note_reply_audio();
      speaker_play(payload, length);
    } else if (active_turn && replying && !repeating) {
      note_reply_audio();
      turn_heard_at = millis();
      reply_bytes += length;
      speaker_play(payload, length);
      if (finish_at) finish_at = millis() + 1000;
    }
  } else if (type == WStype_ERROR) {
    Serial.println("slate.cloud.error: websocket transport error");
  }
}

static void ethernet_event(void*, esp_event_base_t base, int32_t event, void* data) {
  if (!use_ethernet.load()) return;
  if (base == IP_EVENT && event == IP_EVENT_ETH_GOT_IP) {
    auto* address = static_cast<ip_event_got_ip_t*>(data);
    network_up.store(true);
    Serial.printf("slate.net: up " IPSTR "\n", IP2STR(&address->ip_info.ip));
    char status[40];
    snprintf(status, sizeof(status), "net up " IPSTR, IP2STR(&address->ip_info.ip));
    ble_setup_status(status);
  } else if (base == ETH_EVENT && (event == ETHERNET_EVENT_DISCONNECTED || event == ETHERNET_EVENT_STOP)) {
    network_up.store(false);
    Serial.println("slate.net: down");
    ble_setup_status("net down");
  }
}

static bool start_ethernet() {
#if CONFIG_ETH_USE_OPENETH
  if (!ethernet) {
    esp_netif_config_t netif_config = ESP_NETIF_DEFAULT_ETH();
    ethernet_netif = esp_netif_new(&netif_config);
    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    mac_config.flags |= ETH_MAC_FLAG_PIN_TO_CORE;
    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    phy_config.phy_addr = 1;
    phy_config.reset_gpio_num = -1;
    esp_eth_mac_t* mac = esp_eth_mac_new_openeth(&mac_config);
    esp_eth_phy_t* phy = esp_eth_phy_new_dp83848(&phy_config);
    if (!ethernet_netif || !mac || !phy) {
      Serial.println("slate.net: ethernet allocation failed");
      if (mac) mac->del(mac);
      if (phy) phy->del(phy);
      if (ethernet_netif) esp_netif_destroy(ethernet_netif);
      ethernet_netif = nullptr;
      return false;
    }
    esp_eth_config_t config = ETH_DEFAULT_CONFIG(mac, phy);
    esp_err_t result = esp_eth_driver_install(&config, &ethernet);
    if (result != ESP_OK) {
      Serial.printf("slate.net: ethernet install failed %s\n", esp_err_to_name(result));
      mac->del(mac);
      phy->del(phy);
      esp_netif_destroy(ethernet_netif);
      ethernet_netif = nullptr;
      return false;
    }
    ESP_ERROR_CHECK(esp_netif_attach(ethernet_netif, esp_eth_new_netif_glue(ethernet)));
    ESP_ERROR_CHECK(esp_event_handler_register(ETH_EVENT, ESP_EVENT_ANY_ID, ethernet_event, nullptr));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_GOT_IP, ethernet_event, nullptr));
  }
  esp_err_t result = esp_eth_start(ethernet);
  ethernet_started = result == ESP_OK;
  if (!ethernet_started) Serial.printf("slate.net: ethernet start failed %s\n", esp_err_to_name(result));
  return ethernet_started;
#else
  Serial.println("slate.net: simulator Ethernet unavailable; provision Wi-Fi on this board");
  return false;
#endif
}

static void connect_network() {
  use_ethernet.store(mode == "eth");
  socket.disconnect();
  configured = false;
  ready.store(false);
  network_up.store(false);
  if (WiFi.getMode() != WIFI_OFF) WiFi.disconnect(true);
  if (ethernet_started) {
    esp_eth_stop(ethernet);
    ethernet_started = false;
  }
  Serial.println("slate.net: down");
  if (mode == "eth") {
    start_ethernet();
  } else if (mode == "wifi" && ssid.length()) {
    WiFi.mode(WIFI_STA);
    WiFi.setTxPower(WIFI_POWER_15dBm);
    WiFi.setAutoReconnect(true);
    wifi_heard_at.store(millis());
    WiFi.begin(ssid.c_str(), password.c_str());
  }
}

static char* provision_field(char*& cursor) {
  while (*cursor == ' ') ++cursor;
  if (!*cursor) return nullptr;
  char quote = *cursor == '\"' || *cursor == '\'' ? *cursor++ : 0;
  char* field = cursor;
  if (quote) {
    char* end = strchr(cursor, quote);
    if (!end) {
      cursor += strlen(cursor);
      return nullptr;
    }
    cursor = end;
  } else {
    cursor = strchr(cursor, ' ');
    if (!cursor) {
      cursor = field + strlen(field);
      return field;
    }
  }
  *cursor++ = 0;
  return field;
}

static bool save_preference(const char* key, const String& value) {
  if (!preferences_open) preferences_open = preferences.begin("slate-cloud", false);
  if (!preferences_open) {
    Serial.println("slate.net: provisioning storage unavailable");
    ble_setup_status("error storage");
    return false;
  }
  if (preferences.putString(key, value) == value.length()) return true;
  Serial.printf("slate.net: provisioning save failed %s\n", key);
  ble_setup_status("error storage");
  return false;
}

static void provision(char* line) {
  if (!strcmp(line, "setup")) {
    if (!ble_setup_active()) net_saved = cloud_saved = false;
    socket.disconnect();
    ready.store(false);
    ble_setup_start();
    return;
  }
  if (!strcmp(line, "net scan")) {
    WiFi.disconnect();
    int found = WiFi.scanNetworks();
    Serial.printf("slate.net: scan found %d networks\n", found);
    for (int i = 0; i < found; ++i) {
      Serial.printf("slate.net: ssid=\"%s\" rssi=%d channel=%d\n", WiFi.SSID(i).c_str(),
                    WiFi.RSSI(i), WiFi.channel(i));
    }
    WiFi.scanDelete();
    wifi_heard_at.store(millis());
    if (mode == "wifi" && ssid.length()) WiFi.begin(ssid.c_str(), password.c_str());
    return;
  }
  if (!strcmp(line, "net eth")) {
    join_deadline = 0;
    net_saved = false;
    mode = "eth";
    if (!save_preference("mode", mode)) return;
    net_saved = true;
    ble_setup_status("saved net");
    connect_network();
  } else if (!strncmp(line, "net wifi ", 9)) {
    char* cursor = line + 9;
    char* network = provision_field(cursor);
    char* secret = provision_field(cursor);
    while (*cursor == ' ') ++cursor;
    if (!network || !*network || !secret || *cursor || strlen(network) > 32 || strlen(secret) > 64) {
      Serial.println("slate.net: invalid wifi provisioning");
      ble_setup_status("error wifi");
      return;
    }
    if (!join_deadline) {
      saved_mode = mode;
      saved_ssid = ssid;
      saved_password = password;
    }
    net_saved = false;
    ssid = network;
    password = secret;
    mode = "wifi";
    join_deadline = (millis() + JOIN_MS) | 1;
    Serial.printf("slate.net: joining %s\n", ssid.c_str());
    ble_setup_status("joining wifi");
    connect_network();
    return;
  } else if (!strncmp(line, "cloud ", 6)) {
    char* secret = strchr(line + 6, ' ');
    if (!secret || !(String(line + 6).startsWith("ws://") || String(line + 6).startsWith("wss://"))) {
      Serial.println("slate.cloud: invalid provisioning");
      ble_setup_status("error cloud");
      return;
    }
    *secret++ = 0;
    cloud_saved = false;
    url = line + 6;
    token = secret;
    if (!url.length() || !token.length() || token.indexOf('\r') >= 0 || token.indexOf('\n') >= 0) {
      Serial.println("slate.cloud: invalid provisioning");
      ble_setup_status("error cloud");
      return;
    }
    if (!save_preference("url", url)) return;
    if (!save_preference("token", token)) return;
    socket.disconnect();
    ready.store(false);
    configured = false;
    retry_ms = 1000;
    provisioned.store(true);
    Serial.println("slate.cloud: provisioned");
    cloud_saved = true;
    ble_setup_status("saved cloud");
  } else {
    Serial.println("slate.net: invalid provisioning command");
    ble_setup_status("error command");
    return;
  }
  if (net_saved && cloud_saved) {
    ble_setup_finish();
  }
}

static bool configure_socket() {
  bool secure = url.startsWith("wss://");
  size_t offset = secure ? 6 : 5;
  int slash = url.indexOf('/', offset);
  String host = slash < 0 ? url.substring(offset) : url.substring(offset, slash);
  String path = slash < 0 ? "/" : url.substring(slash);
  int colon = host.indexOf(':');
  uint16_t port = secure ? 443 : 80;
  if (colon >= 0) {
    int number = host.substring(colon + 1).toInt();
    if (number <= 0 || number > 65535) return false;
    port = number;
    host = host.substring(0, colon);
  }
  if (!host.length()) return false;
  if (secure) socket.beginSslWithCA(host.c_str(), port, path.c_str(), CLOUD_CA, "");
  else socket.begin(host.c_str(), port, path.c_str(), "");
  socket.setExtraHeaders("");
  socket.setAuthorization(("Bearer " + token).c_str());
  socket.setReconnectInterval(retry_ms);
  socket.enableHeartbeat(15000, 10000, 3);
  return true;
}

#ifdef SLATE_MULTI_WIFI
static bool store_preference(const String& key, const String& value) {
  if (!preferences_open) preferences_open = preferences.begin("slate-cloud", false);
  if (!preferences_open) return false;
  bool present = preferences.isKey(key.c_str());
  if (!value.length()) return !present || preferences.remove(key.c_str());
  if (present && preferences.getString(key.c_str()) == value) return true;
  return preferences.putString(key.c_str(), value) == value.length();
}

static void remember_network() {
  String old_ssids[KNOWN_NETWORKS], old_passwords[KNOWN_NETWORKS];
  int slot = KNOWN_NETWORKS - 1;
  for (int i = 0; i < KNOWN_NETWORKS; ++i) {
    old_ssids[i] = known_ssids[i];
    old_passwords[i] = known_passwords[i];
    if (known_ssids[i] == ssid && slot == KNOWN_NETWORKS - 1) slot = i;
  }
  for (int i = slot; i > 0; --i) {
    known_ssids[i] = known_ssids[i - 1];
    known_passwords[i] = known_passwords[i - 1];
  }
  known_ssids[0] = ssid;
  known_passwords[0] = password;
  bool saved = store_preference("mode", mode) && store_preference("ssid", ssid) &&
               store_preference("password", password);
  for (int i = 0; saved && i < KNOWN_NETWORKS; ++i) {
    if (known_ssids[i] == old_ssids[i] && known_passwords[i] == old_passwords[i]) continue;
    saved = store_preference("known_ssid" + String(i), known_ssids[i]) &&
            store_preference("known_pass" + String(i), known_passwords[i]);
  }
  if (saved) Serial.printf("slate.net: saved %s as the last good network\n", ssid.c_str());
  else Serial.println("slate.net: could not save the network list");
}

static void load_known_networks() {
  for (int i = 0; i < KNOWN_NETWORKS; ++i) {
    String ssid_key = "known_ssid" + String(i), password_key = "known_pass" + String(i);
    known_ssids[i] = preferences.isKey(ssid_key.c_str()) ? preferences.getString(ssid_key.c_str()) : "";
    known_passwords[i] = preferences.isKey(password_key.c_str()) ? preferences.getString(password_key.c_str()) : "";
  }
}

static bool in_range(int found, int k) {
  for (int i = 0; i < found; ++i) {
    if (WiFi.SSID(i) == known_ssids[k]) return true;
  }
  return false;
}

static int strongest_known(int found, int skip) {
  int choice = -1;
  int best = -1000;
  for (int i = 0; i < found; ++i) {
    for (int k = 0; k < KNOWN_NETWORKS; ++k) {
      if (k != skip && known_ssids[k].length() && WiFi.SSID(i) == known_ssids[k] &&
          WiFi.RSSI(i) > best) {
        best = WiFi.RSSI(i);
        choice = k;
      }
    }
  }
  return choice;
}

static int pick_network(int found) {
  if (known_ssids[0].length() && last_rejoin != 0 && in_range(found, 0)) return 0;
  int choice = strongest_known(found, last_rejoin);
  return choice >= 0 ? choice : strongest_known(found, -1);
}

static void rejoin_wifi() {
  int known = 0;
  for (int i = 0; i < KNOWN_NETWORKS; ++i) known += known_ssids[i].length() > 0;
  if (known < 2) {
    WiFi.reconnect();
    return;
  }
  WiFi.disconnect();
  int found = WiFi.scanNetworks();
  int choice = pick_network(found);
  WiFi.scanDelete();
  wifi_heard_at.store(millis());
  if (found < 0) Serial.printf("slate.net: scan failed %d\n", found);
  else if (choice < 0) Serial.printf("slate.net: no saved network in range, scan found %d\n", found);
  last_rejoin = choice;
  if (choice >= 0 && (known_ssids[choice] != ssid || known_passwords[choice] != password)) {
    ssid = known_ssids[choice];
    password = known_passwords[choice];
    Serial.printf("slate.net: switching to %s\n", ssid.c_str());
  }
  WiFi.begin(ssid.c_str(), password.c_str());
}
#endif

static void prefer_public_dns() {
  IPAddress primary(1, 1, 1, 1);
  IPAddress offered = WiFi.dnsIP(0);
  if (offered == primary) return;
  WiFi.setDNS(primary, offered != IPAddress() ? offered : IPAddress(8, 8, 8, 8));
}

static void cloud_task(void* starter) {
  if (!Network.begin()) {
    Serial.println("slate.net: stack initialization failed");
    xTaskNotifyGive(static_cast<TaskHandle_t>(starter));
    vTaskDelete(nullptr);
  }
  nvs_handle_t stored;
  esp_err_t result = nvs_open("slate-cloud", NVS_READONLY, &stored);
  if (result == ESP_OK) {
    nvs_close(stored);
    preferences_open = preferences.begin("slate-cloud", false);
    if (preferences_open) {
      mode = preferences.isKey("mode") ? preferences.getString("mode") : "";
      ssid = preferences.isKey("ssid") ? preferences.getString("ssid") : "";
      password = preferences.isKey("password") ? preferences.getString("password") : "";
      url = preferences.isKey("url") ? preferences.getString("url") : "";
      token = preferences.isKey("token") ? preferences.getString("token") : "";
#ifdef SLATE_MULTI_WIFI
      load_known_networks();
#endif
    }
  } else if (result != ESP_ERR_NVS_NOT_FOUND) {
    Serial.printf("slate.net: provisioning load failed %s\n", esp_err_to_name(result));
  }
  provisioned.store(url.length() && token.length());
  ble_setup_boot(!url.length() || !token.length());
  WiFi.onEvent([](arduino_event_id_t event, arduino_event_info_t info) {
    if (use_ethernet.load()) return;
    if (event == ARDUINO_EVENT_WIFI_STA_CONNECTED) {
      wifi_heard_at.store(millis());
    } else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
      network_up.store(true);
      Serial.printf("slate.net: up %s rssi=%d dBm ssid=%s\n", WiFi.localIP().toString().c_str(),
                    WiFi.RSSI(), WiFi.SSID().c_str());
      String status = "net up " + WiFi.localIP().toString();
      ble_setup_status(status.c_str());
    } else if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
#ifdef SLATE_MULTI_WIFI
      if (network_up.exchange(false)) wifi_heard_at.store(millis());
#else
      network_up.store(false);
      wifi_heard_at.store(millis());
#endif
      Serial.printf("slate.net: down reason=%u\n", info.wifi_sta_disconnected.reason);
      ble_setup_status("net down");
    }
  });
  socket.onEvent(socket_event);
  connect_network();
  xTaskNotifyGive(static_cast<TaskHandle_t>(starter));
  Provision command;
  CloudEvent event;
  bool clock_started = false;
  bool was_up = false;
  for (;;) {
    while (xQueueReceive(provisions, &command, 0) == pdTRUE) {
      provision(command.line);
      memset(&command, 0, sizeof(command));
    }
    bool up = network_up.load();
    if (up && !was_up) {
      retry_ms = 1000;
      socket.setReconnectInterval(retry_ms);
      rejoin_wait = REJOIN_FIRST_MS;
#ifdef SLATE_MULTI_WIFI
      last_rejoin = -1;
#endif
    }
    was_up = up;
    if (join_deadline && up) {
      join_deadline = 0;
      if (save_preference("mode", mode) && save_preference("ssid", ssid) &&
          save_preference("password", password)) {
        net_saved = true;
        Serial.printf("slate.net: saved %s\n", ssid.c_str());
        ble_setup_status("saved net");
        if (cloud_saved) ble_setup_finish();
      }
    } else if (join_deadline && int32_t(millis() - join_deadline) >= 0) {
      join_deadline = 0;
      Serial.printf("slate.net: could not join %s; kept the previous network\n", ssid.c_str());
      ble_setup_status("error wifi join");
      mode = saved_mode;
      ssid = saved_ssid;
      password = saved_password;
      connect_network();
    } else if (!join_deadline && !up && mode == "wifi" && ssid.length() && !ble_setup_active() &&
               millis() - wifi_heard_at.load() >= rejoin_wait) {
      wifi_heard_at.store(millis());
      Serial.printf("slate.net: rejoining %s after %lu s quiet\n", ssid.c_str(), rejoin_wait / 1000);
#ifdef SLATE_MULTI_WIFI
      rejoin_wifi();
#else
      WiFi.reconnect();
#endif
      rejoin_wait = std::min(rejoin_wait * 2, REJOIN_LONGEST_MS);
    }
#ifdef SLATE_MULTI_WIFI
    if (connected && !use_ethernet.load() && mode == "wifi" && ssid.length() &&
        (ssid != known_ssids[0] || password != known_passwords[0])) {
      remember_network();
    }
#endif
    if (network_up.load() && !ble_setup_active()) {
      if (!clock_started) {
        configTime(0, 0, "pool.ntp.org", "time.cloudflare.com");
        clock_started = true;
      }
      if (!use_ethernet.load() && !connected) prefer_public_dns();
      if (url.length() && token.length() && !configured) {
        configured = configure_socket();
        if (!configured) Serial.println("slate.cloud: invalid URL");
      }
      if (configured) socket.poll();
    } else if (connected) {
      socket.disconnect();
    }
    while (xQueueReceive(events, &event, 0) == pdTRUE) {
      if (!connected) continue;
      if (event.answer) {
        answer_approval(event.answer == 1);
      } else if (event.toggle_live) {
        flush_speech();
        if (live.exchange(!live.load())) {
          send_type("hangup");
          slate_request_state(IDLE);
          Serial.println("slate.live: hangup");
        } else {
          if (active_turn) send_turn("cancel");
          drop_turn();
          error_at = 0;
          slate_request_state_unless_muted(SLATE_LISTEN);
          send_type("live");
          Serial.println("slate.live: requested");
        }
      } else if (live.load() && !event.bytes) {
        if (event.state == IDLE) {
          flush_speech();
          send_type("hangup");
          live.store(false);
          slate_request_state(IDLE);
          Serial.println("slate.live: hangup");
        }
      } else if (event.bytes) {
        if (recording || live.load()) {
          if (socket.sendBIN(event.audio, event.bytes)) {
            mic_sent_at = millis() | 1;
            display_set_mic_live(true);
          } else {
            Serial.println("slate.cloud: audio send failed");
          }
        }
      } else if (event.state == SLATE_LISTEN) {
        begin_turn();
      } else if (event.state == SLATE_TRANSCRIBE && recording) {
        end_at = millis() + END_TAIL_MS;
      } else if (event.state == SLATE_TRANSCRIBE && !active_turn) {
        Serial.println("slate.cloud: no recording to send");
        slate_request_state_from(SLATE_TRANSCRIBE, IDLE);
      } else if ((event.state == IDLE || (event.state == SLATE_MUTE && recording)) &&
                 active_turn) {
        send_turn("cancel");
        drop_turn();
      }
    }
    if (end_at && int32_t(millis() - end_at) >= 0) {
      end_at = 0;
      recording = false;
      turn_heard_at = millis();
      send_turn("end");
    }
    SlateState state = slate_get_state();
    if (connected && active_turn && !live.load() &&
        (state == SLATE_TRANSCRIBE || state == SLATE_RESPOND) &&
        millis() - turn_heard_at >= TURN_SILENCE_MS) {
      Serial.println("slate.cloud.error: the cloud stopped answering this turn");
      interrupt_turn("cloud stopped answering");
      send_turn("cancel");
      drop_turn();
      flush_speech();
      slate_request_state_from(state, IDLE);
    }
    if (finish_at && int32_t(millis() - finish_at) >= 0 &&
        (!speaker_playing() || millis() - finish_at >= DRAIN_LIMIT_MS)) {
      finish_reply();
    }
    if (delivery_count) confirm_deliveries(false);
    if (mic_sent_at && int32_t(millis() - mic_sent_at) >= int32_t(MIC_LIVE_MS)) {
      mic_sent_at = 0;
      display_set_mic_live(false);
    }
    display_set_link(!network_up.load() ? LinkStatus::NO_WIFI
                     : ready.load()     ? LinkStatus::ONLINE
                                        : LinkStatus::NO_CLOUD);
    if (error_at && int32_t(millis() - error_at) >= 0) {
      error_at = 0;
      slate_request_state_from(SLATE_ERROR, IDLE);
    }
    perf_stack(PerfTask::CLOUD);
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

static void backpressure() {
  static uint32_t last_drop;
  if (millis() - last_drop >= 1000) {
    Serial.println("slate.cloud: microphone backpressure");
    last_drop = millis();
  }
}

static void send_audio(const uint8_t* audio, size_t bytes) {
  if (uxQueueSpacesAvailable(events) < 3) {
    backpressure();
    return;
  }
  CloudEvent event = {};
  event.bytes = bytes;
  memcpy(event.audio, audio, bytes);
  if (xQueueSend(events, &event, 0) != pdTRUE) Serial.println("slate.cloud: audio queue full");
}

#ifdef SLATE_BOARD_S3
static QueueHandle_t frames;
static OpusEncoder* encoder;

static void encode(void*) {
  int16_t frame[MIC_FRAME_SAMPLES];
  uint8_t packet[MIC_FRAME_SAMPLES * sizeof(int16_t)];
  uint32_t encoded = 0;
  for (;;) {
    xQueueReceive(frames, frame, portMAX_DELAY);
    int bytes = opus_encode(encoder, frame, MIC_FRAME_SAMPLES, packet, sizeof(packet));
    if (bytes > 0) send_audio(packet, bytes);
    else Serial.printf("slate.cloud: opus encode failed %d\n", bytes);
    if (++encoded == 100) {
      Serial.printf("slate.cloud: opus %d bytes per 20 ms, stack left %u\n", bytes,
                    unsigned(uxTaskGetStackHighWaterMark(nullptr)));
    }
  }
}

static void start_encoder() {
  int error = OPUS_OK;
  encoder = opus_encoder_create(MIC_SAMPLE_HZ, 1, OPUS_APPLICATION_VOIP, &error);
  configASSERT(error == OPUS_OK);
  opus_encoder_ctl(encoder, OPUS_SET_BITRATE(24000));
  opus_encoder_ctl(encoder, OPUS_SET_COMPLEXITY(3));
  frames = xQueueCreateWithCaps(50, sizeof(int16_t) * MIC_FRAME_SAMPLES, MALLOC_CAP_SPIRAM);
  configASSERT(frames);
  configASSERT(xTaskCreatePinnedToCoreWithCaps(encode, "Opus", 32768, nullptr, 2, nullptr, 1,
                                               MALLOC_CAP_SPIRAM) == pdPASS);
}

static void queue_frame(const int16_t* samples, size_t count) {
  static int16_t pending[MIC_FRAME_SAMPLES];
  static size_t pending_count;
  while (count) {
    size_t take = std::min(count, MIC_FRAME_SAMPLES - pending_count);
    memcpy(pending + pending_count, samples, take * sizeof(int16_t));
    pending_count += take;
    samples += take;
    count -= take;
    if (pending_count == MIC_FRAME_SAMPLES) {
      if (xQueueSend(frames, pending, 0) != pdTRUE) backpressure();
      pending_count = 0;
    }
  }
}
#endif

void cloud_start() {
#ifdef SLATE_BOARD_S3
  events = xQueueCreateWithCaps(100, sizeof(CloudEvent), MALLOC_CAP_SPIRAM);
#else
  events = xQueueCreate(10, sizeof(CloudEvent));
#endif
  provisions = xQueueCreate(2, sizeof(Provision));
  configASSERT(events && provisions);
#ifdef SLATE_BOARD_S3
  start_encoder();
#endif
  configASSERT(xTaskCreatePinnedToCore(cloud_task, "Cloud", 8192, xTaskGetCurrentTaskHandle(), 1, nullptr, 0) == pdPASS);
  ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
}

void cloud_provision(const char* line) {
  Provision command = {};
  if (strlen(line) >= sizeof(command.line)) {
    Serial.println("slate.net: provisioning command too long");
    ble_setup_status("error length");
    return;
  }
  strcpy(command.line, line);
  if (xQueueSend(provisions, &command, 0) != pdTRUE) {
    Serial.println("slate.net: provisioning queue full");
    ble_setup_status("error busy");
  }
  memset(&command, 0, sizeof(command));
}

void cloud_state(SlateState state) {
  if (!events) return;
  if (!ready.load()) {
    if (state == SLATE_TRANSCRIBE && provisioned.load()) {
      Serial.println("slate.cloud: offline; recording not sent");
      slate_request_state_from(SLATE_TRANSCRIBE, IDLE);
    }
    return;
  }
  CloudEvent event = {};
  event.state = state;
  if (xQueueSend(events, &event, 0) != pdTRUE) Serial.println("slate.cloud: state queue full");
}

void cloud_audio(const int16_t* samples, size_t count) {
  SlateState state = slate_get_state();
  bool talking = state == SLATE_LISTEN || (state == SLATE_TRANSCRIBE && recording.load());
  if (!ready.load() || state == SLATE_MUTE || (!live.load() && !talking) || !count ||
      count > MIC_FRAME_SAMPLES) {
    return;
  }
#ifdef SLATE_BOARD_S3
  queue_frame(samples, count);
#else
  send_audio(reinterpret_cast<const uint8_t*>(samples), count * sizeof(int16_t));
#endif
}

bool cloud_approval_pending() { return approval_open.load(); }

void cloud_answer_approval(bool approve) {
  if (!events) return;
  CloudEvent event = {};
  event.answer = approve ? 1 : 2;
  if (xQueueSend(events, &event, 0) != pdTRUE) Serial.println("slate.approval: queue full");
}

void cloud_toggle_live() {
  if (!ready.load()) {
    Serial.println("slate.live: cloud disconnected");
    return;
  }
  CloudEvent event = {};
  event.toggle_live = true;
  if (xQueueSend(events, &event, 0) != pdTRUE) Serial.println("slate.live: control queue full");
}

bool cloud_live() { return live.load(); }

bool cloud_recording() { return recording.load(); }

void cloud_health(JsonDocument& receipt) {
  receipt["network"] = network_up.load();
  receipt["cloud"] = ready.load();
  if (!use_ethernet.load() && WiFi.status() == WL_CONNECTED) receipt["rssi"] = WiFi.RSSI();
  else receipt["rssi"] = nullptr;
}
