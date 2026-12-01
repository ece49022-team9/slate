#include <Arduino.h>
#include <ArduinoJson.h>
#include <Network.h>
#include <Preferences.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <algorithm>
#include <climits>
#include <atomic>
#include <time.h>
#include "console.h"
#include "esp_eap_client.h"
#include "esp_eth.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "mbedtls/x509_crt.h"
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
#include "wifi_login.h"
#ifdef SLATE_HAPTICS
#include "haptics.h"
#endif
#ifdef SLATE_BOARD_S3
#include <opus.h>
#endif

struct CloudEvent {
  SlateState state;
  bool toggle_live;
  bool stop_speech;
  bool hang_up;
  uint8_t answer;
  uint16_t bytes;
  uint8_t audio[MIC_FRAME_SAMPLES * sizeof(int16_t)];
};

struct Provision {
  char line[768];
};

struct WifiLogin {
  String ssid, password, identity, anonymous, domain, ca, ca_key;
  bool enterprise() const { return identity.length() > 0; }
  bool operator==(const WifiLogin& other) const {
    return ssid == other.ssid && password == other.password && identity == other.identity &&
           anonymous == other.anonymous && domain == other.domain && ca_key == other.ca_key;
  }
  bool operator!=(const WifiLogin& other) const { return !(*this == other); }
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
      console_line("slate.cloud: TLS verified");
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
static String mode, url, token;
static WifiLogin wifi;
static String saved_mode;
static WifiLogin saved_wifi;
static String staged_ca;
static char* active_ca;
static bool eap_enabled;
static std::atomic<bool> eap_rejected{false};
static unsigned long rejected_wait;
static constexpr unsigned long REJECTED_FIRST_MS = 60000;
static constexpr unsigned long REJECTED_LONGEST_MS = 900000;
static unsigned long join_deadline;
static constexpr unsigned long JOIN_MS = 20000;
static constexpr unsigned long EAP_JOIN_MS = 30000;
static std::atomic<uint32_t> wifi_heard_at{0};
static constexpr unsigned long REJOIN_FIRST_MS = 15000;
static constexpr unsigned long EAP_REJOIN_FIRST_MS = 3000;
static constexpr unsigned long RESTART_FIRST_MS = 30000;
static constexpr unsigned long RESTART_LONGEST_MS = 240000;
static unsigned long restart_wait = RESTART_FIRST_MS;
static unsigned long wifi_begun_at;
static constexpr unsigned long REJOIN_LONGEST_MS = 30000;
static unsigned long rejoin_wait = REJOIN_FIRST_MS;
#ifdef SLATE_MULTI_WIFI
static constexpr int KNOWN_NETWORKS = 4;
static constexpr int KNOWN_NETWORKS_OR_ONE = KNOWN_NETWORKS;
static WifiLogin known[KNOWN_NETWORKS];
static int last_rejoin = -1;
#else
static constexpr int KNOWN_NETWORKS_OR_ONE = 0;
#endif
static bool configured, connected, active_turn, replying;
static std::atomic<bool> recording{false};
static bool net_saved, cloud_saved;
static String turn_id;
static std::atomic<bool> live{false};
static std::atomic<bool> provisioned{false};
static unsigned long retry_ms = 1000;
static unsigned long finish_at, turn_heard_at, end_at;
static size_t reply_bytes;
static constexpr unsigned long TURN_SILENCE_MS = 120000;
static constexpr unsigned long END_TAIL_MS = 50;
static constexpr unsigned long RELEASE_TAIL_MS = 250;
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
  if (!socket.sendTXT(json)) console_line("slate.cloud: text send failed");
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
    console_printf("slate.delivery: played %s while offline; the cloud will resend it\n", id);
    return;
  }
  JsonDocument document;
  document["type"] = "played";
  document["delivery_id"] = id;
  send_json(document);
  console_printf("slate.delivery: played %s\n", id);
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
      console_printf("slate.delivery: %s lost audio on the way to the speaker\n", delivery.id);
    } else if (done) {
      remember_played(delivery.id);
    } else if (flushing) {
      console_printf("slate.delivery: %s stopped before it finished playing\n", delivery.id);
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
    console_printf("slate.delivery: %s ended before all of its audio arrived\n",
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
    console_line("slate.delivery: ignored an invalid delivery id");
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
    console_printf("slate.delivery: %s already played; not playing it again\n", id);
    send_played(id);
    return;
  }
  if (delivery_count == DELIVERIES) {
    console_printf("slate.delivery: too many items in flight; %s will not be confirmed\n",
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
#ifdef SLATE_HAPTICS
  haptics_cue(outcome == TurnOutcome::COMPLETED ? HapticCue::COMPLETED : HapticCue::FAILED);
#endif
  console_printf("slate.outcome: %s %s%s%s\n",
                outcome == TurnOutcome::COMPLETED ? "completed"
                : outcome == TurnOutcome::UNSUCCESSFUL ? "unsuccessful"
                : outcome == TurnOutcome::UNABLE_TO_CONTINUE ? "unable_to_continue"
                                                             : "interrupted",
                turn, *why ? " " : "", why);
}

static constexpr size_t KNOWN_TURNS = 4;
static String known_turns[KNOWN_TURNS];
static size_t known_next;

static void know_turn(const String& turn, bool fresh) {
  if (fresh) {
    for (String& known : known_turns) known = "";
    known_next = 0;
  }
  known_turns[known_next] = turn;
  known_next = (known_next + 1) % KNOWN_TURNS;
}

static bool known_turn(const char* turn) {
  for (const String& known : known_turns) {
    if (known.length() && known == turn) return true;
  }
  return false;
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
    console_printf("slate.outcome: ignored kind=%s turn=%s\n", kind, turn);
  } else if ((active_turn && turn_id != turn) || (!active_turn && !known_turn(turn)) ||
             (!active_turn && slate_get_state() == SLATE_LISTEN)) {
    console_printf("slate.outcome: ignored %s for turn %s, which this board did not run\n",
                  kind, turn);
  } else if (was_interrupted(turn) && outcome != TurnOutcome::INTERRUPTED) {
    console_printf("slate.outcome: ignored %s for interrupted turn %s\n", kind, turn);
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
    else console_line("slate.display: ignored an invalid reply detail");
  }
  if (!valid) device_screen_detail(document["text"] | "", detail, sizeof(detail));
  if (!*detail) return;
  display_set_text(detail);
  console_printf("slate.display.detail: %s\n", detail);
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
  console_printf("slate.approval: %s %s\n", why, approval.request_id);
  approval.pending = false;
  approval_open.store(false);
  display_set_approval(false);
  slate_event(TurnEvent::APPROVAL_CLOSED);
}

static void open_approval(JsonDocument& document) {
  Approval next = {};
  if (!approval_field(document["run_id"], next.run_id) ||
      !approval_field(document["request_id"], next.request_id)) {
    console_line("slate.approval: ignored a malformed approval request");
    return;
  }
  strncpy(next.turn_id, (document["turn_id"] | ""), APPROVAL_ID_MAX);
  next.pending = true;
  close_approval("replaced");
  approval = next;
  approval_open.store(true);
  display_set_approval(true);
  slate_event(TurnEvent::APPROVAL_OPENED);
  char shown[SCREEN_TEXT_MAX + 1] = {};
  device_screen_detail(document["command"] | "", shown, sizeof(shown));
  if (*shown) display_set_text(shown);
  console_printf("slate.approval: pending %s until answered or cleared: %s\n",
                approval.request_id, shown);
}

static void receive_approval_moot(JsonDocument& document) {
  const char* request = document["request_id"] | "";
  char note[SCREEN_TEXT_MAX + 1] = {};
  device_screen_detail(document["message"] | "That answer no longer applies.", note,
                       sizeof(note));
  if (approval.pending && !strcmp(request, approval.request_id)) close_approval("moot");
  if (*note) display_set_text(note);
  console_printf("slate.approval: moot %s: %s\n", request, note);
}

static void receive_approval_cleared(JsonDocument& document) {
  const char* request = document["request_id"] | "";
  if (!approval.pending || strcmp(request, approval.request_id)) {
    console_printf("slate.approval: ignored a clear for %s\n", request);
    return;
  }
  close_approval("cleared by the cloud");
}

static void answer_approval(bool approve) {
  if (!approval.pending) {
    console_line("slate.approval: nothing is waiting for approval");
    return;
  }
  if (!connected) {
    console_line("slate.approval: offline; the answer was not sent");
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
  finish_at = end_at = 0;
  reply_bytes = 0;
  close_approval("superseded by a new turn");
  flush_speech();
  turn_id = id;
  know_turn(turn_id, true);
  active_turn = recording = true;
  replying = text_shown = false;
  turn_heard_at = millis();
  JsonDocument start;
  start["type"] = "start";
  start["turn_id"] = turn_id;
  static const char* const origins[] = {"", "wake", "button", "follow_up"};
  TurnOrigin origin = slate_turn_origin();
  if (origin != TurnOrigin::NONE) start["origin"] = origins[uint8_t(origin)];
  send_json(start);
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
  console_printf("slate.reply.audio: %u bytes\n", unsigned(reply_bytes));
  seal_delivery();
  repeating = false;
  drop_turn();
  slate_event(TurnEvent::REPLY_DONE);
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
    console_printf("slate.display: dropped a glance: %s\n", why);
    return;
  }
  const char* current = getenv("TZ");
  if (update.tz[0] && (!current || strcmp(current, update.tz))) {
    setenv("TZ", update.tz, 1);
    tzset();
  }
  display_set_glance(update.glance, update.ttl_s);
  console_line("slate.display: glance");
}

static void receive_card(JsonDocument& document, size_t length, const char* incoming_turn) {
  if (!active_turn || !turn_id.length() || turn_id != incoming_turn) {
    console_printf("slate.display: dropped a card for another turn %s\n", incoming_turn);
    return;
  }
  DisplayCard card;
  char why[64] = "frame is over 1 KB";
  CardVerdict verdict = length > CARD_FRAME_LIMIT
                            ? CardVerdict::REJECT
                            : card_parse(document.as<JsonVariantConst>(), card, why, sizeof(why));
  if (verdict == CardVerdict::REJECT) {
    console_printf("slate.display: dropped a %s card: %s\n", document["kind"] | "?", why);
  } else if (verdict == CardVerdict::CANCEL_TIMER) {
    display_cancel_timer();
    console_line("slate.display: timer cancelled");
  } else {
    display_set_card(card);
    text_shown = true;
    console_printf("slate.display: card %s\n", document["kind"] | "");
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

static void receive_settings(JsonDocument& document) {
  JsonVariantConst volume = document["volume"];
  if (volume.is<int>() && volume.as<int>() >= 0 && volume.as<int>() <= 100) {
    speaker_set_volume(uint8_t(volume.as<int>()));
    console_printf("slate.speaker: volume %d%%\n", volume.as<int>());
  }
  if ((document["mute"] | false) == true) {
    console_line("slate.mute: muted from the cloud; only the device can unmute");
    slate_event(TurnEvent::REMOTE_MUTE);
  }
}

static int reported_state = -1;

static void report_state(SlateState state) {
  int& reported = reported_state;
  bool resting = state == IDLE || state == SLATE_MUTE;
  int value = resting ? (state == SLATE_MUTE ? 2 : 1) : 0;
  if (!connected || value == reported) return;
  reported = value;
  JsonDocument document;
  document["type"] = "device_state";
  document["resting"] = resting;
  document["muted"] = state == SLATE_MUTE;
  send_json(document);
}

static void receive_text(uint8_t* payload, size_t length) {
  if (length > 8192) {
    console_line("slate.cloud.error: text frame too large");
    return;
  }
  JsonDocument document;
  if (deserializeJson(document, payload, length)) {
    console_line("slate.cloud.error: invalid JSON");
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
      console_printf("slate.live: started %s\n", document["call_id"] | "");
    } else if (!strcmp(state, "ended")) {
      String line = "slate.live: ended " + String(document["seconds"] | 0.0) + "s";
      const char* error = document["error"] | "";
      if (*error) line += " error=" + String(error);
      console_line(line);
      if (live.exchange(false)) slate_event(TurnEvent::LIVE_ENDED);
    }
    return;
  }
  if (!strcmp(type, "heard") || !strcmp(type, "said")) {
    console_printf("slate.live.%s: %s\n", type, document["text"] | "");
    return;
  }
  if (live.load()) {
    if (!strcmp(type, "error")) {
      console_printf("slate.cloud.error: %s\n", document["message"] | "unknown error");
      return;
    }
    if (!strcmp(type, "reply") || !strcmp(type, "transcript") ||
        !strcmp(type, "turn") || !strcmp(type, "cancelled")) return;
  }
  const char* incoming_turn = document["turn_id"] | "";
  if (!strcmp(type, "turn")) return;
  if (!strcmp(type, "settings")) {
    receive_settings(document);
    return;
  }
  if (!strcmp(type, "tasks")) {
    int running = document["running"] | -1;
    if (running >= 0 && running <= 99) {
      display_set_background(uint8_t(running));
      console_printf("slate.tasks: %d running in the background\n", running);
    }
    return;
  }
  if (!strcmp(type, "endpoint")) {
    const char* hint = document["state"] | "";
    if (active_turn && recording && turn_id == incoming_turn &&
        (!strcmp(hint, "done") || !strcmp(hint, "pending"))) {
      console_printf("slate.endpoint: %s\n", hint);
      slate_event(!strcmp(hint, "done") ? TurnEvent::HINT_DONE : TurnEvent::HINT_PENDING);
    }
    return;
  }
#ifdef SLATE_TFT
  if (!strcmp(type, "glance")) {
    receive_glance(document, length);
    return;
  }
#endif
  bool announcement = (document["announcement"] | false) || (document["replay"] | false);
  bool global_error = !strcmp(type, "error") && !incoming_turn[0];
  SlateState now = slate_get_state();
  bool adopted = false;
  if (announcement && !active_turn && !live.load() &&
      (now == IDLE || now == SLATE_MUTE || now == SLATE_FOLLOW) &&
      incoming_turn[0]) {
    active_turn = true;
    adopted = true;
    turn_id = incoming_turn;
    know_turn(turn_id, false);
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
    console_printf("slate.cloud: ignored %s for another turn\n", type);
    return;
  }
  turn_heard_at = millis();
  if (!strcmp(type, "transcript")) {
    if (document["final"] | false) console_printf("slate.transcript: %s\n", document["text"] | "");
#ifdef SLATE_TFT
    show_transcript(document);
#endif
  } else if (!strcmp(type, "reply")) {
    begin_delivery(document["delivery_id"], document["final"] | false);
    active_turn = true;
    if (!repeating) {
      replying = true;
      slate_event(adopted ? TurnEvent::ANNOUNCEMENT : TurnEvent::REPLY_AUDIO);
    }
    if (document["final"] | false) {
      console_printf("slate.reply: %s\n", document["text"] | "");
      if (document["expects_reply"] | false) slate_event(TurnEvent::EXPECTS_REPLY);
      if ((document["mute"] | false) == true) slate_event(TurnEvent::REMOTE_MUTE);
      JsonVariantConst volume = document["volume"];
      if (volume.is<int>() && volume.as<int>() >= 0 && volume.as<int>() <= 100) {
        speaker_set_volume(uint8_t(volume.as<int>()));
      }
      if (!repeating) show_detail(document);
      finish_at = millis() + 1000;
    }
  } else if (!strcmp(type, "tool")) {
    console_printf("slate.cloud.tool: %s\n", document["tool"] | "");
#ifdef SLATE_TFT
    show_tool(document);
#endif
  } else if (!strcmp(type, "approval")) {
    console_line("slate.cloud.approval: requested");
    open_approval(document);
  } else if (!strcmp(type, "error")) {
    console_printf("slate.cloud.error: %s\n", document["message"] | "unknown error");
    if (active_turn && turn_id.length() && turn_id == incoming_turn) {
      latch_outcome(TurnOutcome::UNSUCCESSFUL, turn_id.c_str(), "error");
    }
    drop_turn();
    slate_event(TurnEvent::FAILED);
  } else if (!strcmp(type, "cancelled")) {
    const char* message = document["message"] | "";
    if (*message) console_printf("slate.cloud: cancelled %s\n", message);
    drop_turn();
    flush_speech();
    slate_event(TurnEvent::CANCELLED);
  }
}

static void note_reply_audio() {
  static uint32_t last_audio;
  if (millis() - last_audio > 700) console_line("slate.speaker: reply audio");
  last_audio = millis();
}

static void socket_event(WStype_t type, uint8_t* payload, size_t length) {
  if (type == WStype_CONNECTED) {
    connected = true;
    ready.store(true);
    retry_ms = 1000;
    socket.setReconnectInterval(retry_ms);
    console_line("slate.cloud: connected");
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
    reported_state = -1;
    report_state(slate_get_state());
    if (slate_get_state() == SLATE_LISTEN && !live.load()) begin_turn();
  } else if (type == WStype_DISCONNECTED) {
    ready.store(false);
    bool interrupted = active_turn || live.load();
    if (live.exchange(false)) console_line("slate.live: ended disconnected");
    connected = false;
    close_approval("link lost; the server keeps it and asks again");
    interrupt_turn("cloud link lost");
    flush_speech();
    drop_turn();
    console_printf("slate.cloud: disconnected %.*s\n", int(length), payload ? reinterpret_cast<char*>(payload) : "");
    socket.setReconnectInterval(retry_ms);
    retry_ms = min(retry_ms * 2, 30000UL);
    if (interrupted) console_line("slate.cloud: the turn was interrupted by the lost link");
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
    console_line("slate.cloud.error: websocket transport error");
  }
}

static void ethernet_event(void*, esp_event_base_t base, int32_t event, void* data) {
  if (!use_ethernet.load()) return;
  if (base == IP_EVENT && event == IP_EVENT_ETH_GOT_IP) {
    auto* address = static_cast<ip_event_got_ip_t*>(data);
    network_up.store(true);
    console_printf("slate.net: up " IPSTR "\n", IP2STR(&address->ip_info.ip));
    char status[40];
    snprintf(status, sizeof(status), "net up " IPSTR, IP2STR(&address->ip_info.ip));
    ble_setup_status(status);
  } else if (base == ETH_EVENT && (event == ETHERNET_EVENT_DISCONNECTED || event == ETHERNET_EVENT_STOP)) {
    network_up.store(false);
    console_line("slate.net: down");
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
      console_line("slate.net: ethernet allocation failed");
      if (mac) mac->del(mac);
      if (phy) phy->del(phy);
      if (ethernet_netif) esp_netif_destroy(ethernet_netif);
      ethernet_netif = nullptr;
      return false;
    }
    esp_eth_config_t config = ETH_DEFAULT_CONFIG(mac, phy);
    esp_err_t result = esp_eth_driver_install(&config, &ethernet);
    if (result != ESP_OK) {
      console_printf("slate.net: ethernet install failed %s\n", esp_err_to_name(result));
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
  if (!ethernet_started) console_printf("slate.net: ethernet start failed %s\n", esp_err_to_name(result));
  return ethernet_started;
#else
  console_line("slate.net: simulator Ethernet unavailable; provision Wi-Fi on this board");
  return false;
#endif
}

static esp_err_t sign_in_enterprise() {
  if (wifi.ca.length() > WIFI_CA_MAX) return ESP_ERR_INVALID_SIZE;
  const String& outer = wifi.anonymous.length() ? wifi.anonymous : wifi.identity;
  esp_err_t result = esp_eap_client_set_identity(
      reinterpret_cast<const unsigned char*>(outer.c_str()), outer.length());
  if (result == ESP_OK) {
    result = esp_eap_client_set_username(
        reinterpret_cast<const unsigned char*>(wifi.identity.c_str()), wifi.identity.length());
  }
  if (result == ESP_OK) {
    result = esp_eap_client_set_password(
        reinterpret_cast<const unsigned char*>(wifi.password.c_str()), wifi.password.length());
  }
  if (result == ESP_OK) result = esp_eap_client_set_eap_methods(ESP_EAP_TYPE_PEAP);
  if (result == ESP_OK && wifi.ca.length()) {
    if (!active_ca) active_ca = static_cast<char*>(malloc(WIFI_CA_MAX + 1));
    if (!active_ca) return ESP_ERR_NO_MEM;
    memcpy(active_ca, wifi.ca.c_str(), wifi.ca.length() + 1);
    result = esp_eap_client_set_ca_cert(reinterpret_cast<const unsigned char*>(active_ca),
                                        wifi.ca.length() + 1);
  }
  if (result == ESP_OK && wifi.domain.length()) {
    result = esp_eap_client_set_domain_name(wifi.domain.c_str());
  }
  if (result == ESP_OK) result = esp_wifi_sta_enterprise_enable();
  eap_enabled = true;
  return result;
}

static String driver_ssid() {
  wifi_config_t config;
  if (esp_wifi_get_config(WIFI_IF_STA, &config) != ESP_OK) return "";
  const char* name = reinterpret_cast<const char*>(config.sta.ssid);
  return String(name, strnlen(name, sizeof(config.sta.ssid)));
}

static void report_begin(wl_status_t status) {
  if (status != WL_CONNECT_FAILED) return;
  console_printf("slate.net: Wi-Fi did not take %s; restarting Wi-Fi later\n", wifi.ssid.c_str());
}

static void begin_wifi() {
  wifi_begun_at = millis();
  if (eap_enabled) {
    esp_err_t result = esp_wifi_sta_enterprise_disable();
    if (result != ESP_OK) {
      console_printf("slate.net: enterprise sign-in reset failed %s\n", esp_err_to_name(result));
    }
    eap_enabled = false;
  }
  WiFi.setAutoReconnect(!wifi.enterprise());
  if (!wifi.enterprise()) {
    report_begin(WiFi.begin(wifi.ssid.c_str(), wifi.password.c_str()));
    return;
  }
  if (wifi.ca_key.length() && !wifi.ca.length()) {
    console_printf("slate.net: the saved CA certificate for %s is missing; provision it again\n",
                  wifi.ssid.c_str());
    ble_setup_status("error ca missing");
    return;
  }
  esp_err_t result = sign_in_enterprise();
  if (result != ESP_OK) {
    console_printf("slate.net: enterprise sign-in setup failed %s\n", esp_err_to_name(result));
    return;
  }
  console_printf("slate.net: signing in to %s as %s with PEAP and MSCHAPv2\n", wifi.ssid.c_str(),
                wifi.identity.c_str());
  if (!wifi.ca.length()) {
    console_printf("slate.net: warning: %s server certificate not checked; provision its CA "
                  "certificate so a look-alike network cannot take the sign-in\n",
                  wifi.ssid.c_str());
  }
  eap_rejected.store(false);
  report_begin(WiFi.begin(wifi.ssid.c_str(), nullptr, 0, nullptr, false));
  wifi_config_t config;
  result = esp_wifi_get_config(WIFI_IF_STA, &config);
  if (result == ESP_OK) {
    config.sta.threshold.authmode = WIFI_AUTH_WPA2_ENTERPRISE;
    result = esp_wifi_set_config(WIFI_IF_STA, &config);
  }
  if (result == ESP_OK) result = esp_wifi_connect();
  if (result != ESP_OK) console_printf("slate.net: enterprise join failed %s\n", esp_err_to_name(result));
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
  console_line("slate.net: down");
  if (mode == "eth") {
    start_ethernet();
  } else if (mode == "wifi" && wifi.ssid.length()) {
    WiFi.mode(WIFI_STA);
    WiFi.setTxPower(WIFI_POWER_15dBm);
    wifi_heard_at.store(millis());
    rejoin_wait = wifi.enterprise() ? EAP_REJOIN_FIRST_MS : REJOIN_FIRST_MS;
    begin_wifi();
  }
}

__attribute__((noinline)) static bool ca_parses(const String& pem) {
  mbedtls_x509_crt chain;
  mbedtls_x509_crt_init(&chain);
  int result = mbedtls_x509_crt_parse(&chain, reinterpret_cast<const unsigned char*>(pem.c_str()),
                                      pem.length() + 1);
  mbedtls_x509_crt_free(&chain);
  return result == 0;
}

static bool save_preference(const char* key, const String& value) {
  if (!preferences_open) preferences_open = preferences.begin("slate-cloud", false);
  if (!preferences_open) {
    console_line("slate.net: provisioning storage unavailable");
    ble_setup_status("error storage");
    return false;
  }
  if (preferences.putString(key, value) == value.length()) return true;
  console_printf("slate.net: provisioning save failed %s\n", key);
  ble_setup_status("error storage");
  return false;
}

static String read_preference(const String& key) {
  return preferences.isKey(key.c_str()) ? preferences.getString(key.c_str()) : "";
}

static void forget_preference(const char* key) {
  if (preferences.isKey(key)) preferences.remove(key);
}

static String ca_key_for(const String& pem) {
  char key[WIFI_CA_KEY_SIZE];
  wifi_ca_key(pem.c_str(), pem.length(), key);
  return key;
}

static size_t blob_length(const char* key) {
  return preferences.isKey(key) ? preferences.getBytesLength(key) : 0;
}

static String load_ca(const String& key) {
  size_t length = blob_length(key.c_str());
  if (!length || length > WIFI_CA_MAX) return "";
  char* buffer = static_cast<char*>(malloc(length + 1));
  if (!buffer) return "";
  String pem;
  if (preferences.getBytes(key.c_str(), buffer, length) == length) {
    buffer[length] = 0;
    pem = buffer;
  }
  free(buffer);
  return pem.length() == length && ca_key_for(pem) == key ? pem : "";
}

static bool store_ca(const WifiLogin& login) {
  if (!login.ca_key.length()) return true;
  if (!login.ca.length()) return load_ca(login.ca_key).length() > 0;
  if (blob_length(login.ca_key.c_str())) {
    if (load_ca(login.ca_key) == login.ca) return true;
    console_printf("slate.net: CA key %s already holds another certificate\n", login.ca_key.c_str());
    return false;
  }
  return preferences.putBytes(login.ca_key.c_str(), login.ca.c_str(), login.ca.length()) ==
         login.ca.length();
}

static bool store_record(const char* key, const WifiLogin& login) {
  WifiRecord record = {{login.ssid.c_str(), login.password.c_str(), login.identity.c_str(),
                        login.anonymous.c_str(), login.domain.c_str(), login.ca_key.c_str()}};
  unsigned char* bytes = static_cast<unsigned char*>(calloc(1, WIFI_RECORD_MAX));
  if (!bytes) {
    console_printf("slate.net: no memory to save network %s\n", key);
    return false;
  }
  size_t size = encode_wifi_record(record, bytes, WIFI_RECORD_MAX);
  bool saved = size > 0 && preferences.putBytes(key, bytes, size) == size;
  memset(bytes, 0, WIFI_RECORD_MAX);
  free(bytes);
  return saved;
}

static bool load_record(const char* key, WifiLogin& login) {
  size_t size = blob_length(key);
  if (!size) return false;
  unsigned char* bytes = static_cast<unsigned char*>(calloc(1, WIFI_RECORD_MAX));
  WifiRecord record;
  const char* problem = !bytes ? "no memory" : size > WIFI_RECORD_MAX ? "record too long" : nullptr;
  if (!problem && preferences.getBytes(key, bytes, size) != size) problem = "read failed";
  if (!problem) problem = decode_wifi_record(bytes, size, record);
  if (!problem) {
    login = WifiLogin{record.field[0], record.field[1], record.field[2], record.field[3],
                      record.field[4], "", record.field[5]};
  } else {
    console_printf("slate.net: saved network %s unreadable: %s\n", key, problem);
  }
  if (bytes) {
    memset(bytes, 0, WIFI_RECORD_MAX);
    free(bytes);
  }
  return !problem;
}

static void forget_unused_cas();

static bool save_wifi() {
  if (!save_preference("mode", mode)) return false;
  if (!store_ca(wifi) || !store_record("wifi", wifi)) {
    console_line("slate.net: provisioning save failed wifi");
    ble_setup_status("error storage");
    return false;
  }
  forget_preference("ssid");
  forget_preference("password");
  forget_unused_cas();
  return true;
}

static void load_wifi() {
  if (!load_record("wifi", wifi)) wifi = WifiLogin{read_preference("ssid"), read_preference("password")};
  if (wifi.ca_key.length()) wifi.ca = load_ca(wifi.ca_key);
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
    console_printf("slate.net: scan found %d networks\n", found);
    for (int i = 0; i < found; ++i) {
      console_printf("slate.net: ssid=\"%s\" rssi=%d channel=%d\n", WiFi.SSID(i).c_str(),
                    WiFi.RSSI(i), WiFi.channel(i));
    }
    WiFi.scanDelete();
    wifi_heard_at.store(millis());
    if (mode == "wifi" && wifi.ssid.length()) begin_wifi();
    return;
  }
  if (!strcmp(line, "net ca clear")) {
    staged_ca = "";
    console_line("slate.net: ca cleared");
    ble_setup_status("ca cleared");
    return;
  }
  if (!strncmp(line, "net ca add ", 11)) {
    const char* problem = check_ca_line(line + 11, staged_ca.length());
    if (problem) {
      staged_ca = "";
      console_printf("slate.net: invalid ca line: %s\n", problem);
      ble_setup_status("error ca");
      return;
    }
    staged_ca += line + 11;
    staged_ca += '\n';
    console_printf("slate.net: ca staged %u bytes\n", staged_ca.length());
    String status = "ca staged " + String(staged_ca.length());
    ble_setup_status(status.c_str());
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
    WifiFields fields;
    const char* problem = parse_wifi_fields(line + 9, fields);
    String ca = staged_ca;
    staged_ca = "";
    if (!problem && !fields.identity && ca.length()) {
      console_line("slate.net: dropped the staged CA certificate; only enterprise Wi-Fi uses one");
      ca = "";
    }
    if (!problem && fields.identity && *fields.domain && !ca.length()) {
      problem = "server domain needs a CA certificate";
    }
    if (!problem && ca.length() && !ca_parses(ca)) problem = "CA certificate does not parse";
    if (problem) {
      console_printf("slate.net: invalid wifi provisioning: %s\n", problem);
      ble_setup_status("error wifi");
      return;
    }
    if (!join_deadline) {
      saved_mode = mode;
      saved_wifi = wifi;
    }
    net_saved = false;
    wifi = WifiLogin{fields.ssid, fields.password, fields.identity ? fields.identity : "",
                     fields.identity ? fields.anonymous : "", fields.identity ? fields.domain : "", ca,
                     ca.length() ? ca_key_for(ca) : ""};
    mode = "wifi";
    join_deadline = (millis() + (wifi.enterprise() ? EAP_JOIN_MS : JOIN_MS)) | 1;
    console_printf("slate.net: joining %s\n", wifi.ssid.c_str());
    ble_setup_status("joining wifi");
    connect_network();
    return;
  } else if (!strncmp(line, "cloud ", 6)) {
    char* secret = strchr(line + 6, ' ');
    if (!secret || !(String(line + 6).startsWith("ws://") || String(line + 6).startsWith("wss://"))) {
      console_line("slate.cloud: invalid provisioning");
      ble_setup_status("error cloud");
      return;
    }
    *secret++ = 0;
    cloud_saved = false;
    url = line + 6;
    token = secret;
    if (!url.length() || !token.length() || token.indexOf('\r') >= 0 || token.indexOf('\n') >= 0) {
      console_line("slate.cloud: invalid provisioning");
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
    console_line("slate.cloud: provisioned");
    cloud_saved = true;
    ble_setup_status("saved cloud");
  } else {
    console_line("slate.net: invalid provisioning command");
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
static bool store_known(int i) {
  String slot(i), key = "known" + slot;
  bool saved = true;
  if (known[i].ssid.length()) saved = store_record(key.c_str(), known[i]);
  else forget_preference(key.c_str());
  if (saved) {
    forget_preference(("known_ssid" + slot).c_str());
    forget_preference(("known_pass" + slot).c_str());
  }
  return saved;
}

static void remember_network() {
  WifiLogin old[KNOWN_NETWORKS];
  int slot = KNOWN_NETWORKS - 1;
  for (int i = 0; i < KNOWN_NETWORKS; ++i) {
    old[i] = known[i];
    if (known[i].ssid == wifi.ssid && slot == KNOWN_NETWORKS - 1) slot = i;
  }
  for (int i = slot; i > 0; --i) known[i] = known[i - 1];
  known[0] = wifi;
  known[0].ca = "";
  bool saved = save_preference("mode", mode) && store_ca(wifi) && store_record("wifi", wifi);
  for (int i = 0; saved && i < KNOWN_NETWORKS; ++i) {
    if (known[i] != old[i]) saved = store_known(i);
  }
  if (saved) {
    forget_preference("ssid");
    forget_preference("password");
    forget_unused_cas();
    console_printf("slate.net: saved %s as the last good network\n", wifi.ssid.c_str());
  } else {
    console_line("slate.net: could not save the network list");
  }
}

static void load_known_networks() {
  for (int i = 0; i < KNOWN_NETWORKS; ++i) {
    String slot(i);
    if (!load_record(("known" + slot).c_str(), known[i])) {
      known[i] = WifiLogin{read_preference("known_ssid" + slot), read_preference("known_pass" + slot)};
    }
  }
}

static bool in_range(int found, int k) {
  for (int i = 0; i < found; ++i) {
    if (WiFi.SSID(i) == known[k].ssid) return true;
  }
  return false;
}

static int strongest_known(int found, int skip) {
  int choice = -1;
  int best = -1000;
  for (int i = 0; i < found; ++i) {
    for (int k = 0; k < KNOWN_NETWORKS; ++k) {
      if (k != skip && known[k].ssid.length() && WiFi.SSID(i) == known[k].ssid &&
          WiFi.RSSI(i) > best) {
        best = WiFi.RSSI(i);
        choice = k;
      }
    }
  }
  return choice;
}

static int pick_network(int found) {
  if (known[0].ssid.length() && last_rejoin != 0 && in_range(found, 0)) return 0;
  int choice = strongest_known(found, last_rejoin);
  return choice >= 0 ? choice : strongest_known(found, -1);
}

static void rejoin_wifi() {
  int saved = 0;
  for (int i = 0; i < KNOWN_NETWORKS; ++i) saved += known[i].ssid.length() > 0;
  if (saved < 2) {
    WiFi.reconnect();
    return;
  }
  WiFi.disconnect();
  int found = WiFi.scanNetworks();
  int choice = pick_network(found);
  WiFi.scanDelete();
  wifi_heard_at.store(millis());
  if (found < 0) console_printf("slate.net: scan failed %d\n", found);
  else if (choice < 0) console_printf("slate.net: no saved network in range, scan found %d\n", found);
  last_rejoin = choice;
  if (choice >= 0 && known[choice] != wifi) {
    wifi = known[choice];
    if (wifi.ca_key.length()) wifi.ca = load_ca(wifi.ca_key);
    console_printf("slate.net: switching to %s\n", wifi.ssid.c_str());
  }
  begin_wifi();
}
#endif

static void forget_unused_cas() {
  String used[1 + KNOWN_NETWORKS_OR_ONE];
  used[0] = wifi.ca_key;
#ifdef SLATE_MULTI_WIFI
  for (int i = 0; i < KNOWN_NETWORKS; ++i) used[1 + i] = known[i].ca_key;
#endif
  char stale[8][WIFI_CA_KEY_SIZE];
  int count = 0;
  nvs_iterator_t entry = nullptr;
  esp_err_t result = nvs_entry_find(NVS_DEFAULT_PART_NAME, "slate-cloud", NVS_TYPE_BLOB, &entry);
  while (result == ESP_OK && count < 8) {
    nvs_entry_info_t info;
    nvs_entry_info(entry, &info);
    bool in_use = false;
    for (const String& key : used) in_use = in_use || key == info.key;
    if (is_wifi_ca_key(info.key) && !in_use) strcpy(stale[count++], info.key);
    result = nvs_entry_next(&entry);
  }
  nvs_release_iterator(entry);
  for (int i = 0; i < count; ++i) {
    preferences.remove(stale[i]);
    console_printf("slate.net: removed unused CA certificate %s\n", stale[i]);
  }
}

static void prefer_public_dns() {
  IPAddress primary(1, 1, 1, 1);
  IPAddress offered = WiFi.dnsIP(0);
  if (offered == primary) return;
  WiFi.setDNS(primary, offered != IPAddress() ? offered : IPAddress(8, 8, 8, 8));
}

static void cloud_task(void* starter) {
  if (!Network.begin()) {
    console_line("slate.net: stack initialization failed");
    xTaskNotifyGive(static_cast<TaskHandle_t>(starter));
    vTaskDelete(nullptr);
  }
  nvs_handle_t stored;
  esp_err_t result = nvs_open("slate-cloud", NVS_READONLY, &stored);
  if (result == ESP_OK) {
    nvs_close(stored);
    preferences_open = preferences.begin("slate-cloud", false);
    if (preferences_open) {
      mode = read_preference("mode");
      load_wifi();
      if (mode == "wifi" && wifi.ssid.length()) {
        console_printf("slate.net: saved network %s, %u bytes, %s\n", wifi.ssid.c_str(),
                       wifi.ssid.length(), wifi.enterprise() ? "enterprise" : "personal");
      }
      url = read_preference("url");
      token = read_preference("token");
#ifdef SLATE_MULTI_WIFI
      load_known_networks();
#endif
    }
  } else if (result != ESP_ERR_NVS_NOT_FOUND) {
    console_printf("slate.net: provisioning load failed %s\n", esp_err_to_name(result));
  }
  provisioned.store(url.length() && token.length());
  ble_setup_boot(!url.length() || !token.length());
  WiFi.onEvent([](arduino_event_id_t event, arduino_event_info_t info) {
    if (use_ethernet.load()) return;
    if (event == ARDUINO_EVENT_WIFI_STA_CONNECTED) {
      wifi_heard_at.store(millis());
    } else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
      network_up.store(true);
      console_printf("slate.net: up %s rssi=%d dBm ssid=%s\n", WiFi.localIP().toString().c_str(),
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
      if (info.wifi_sta_disconnected.reason == WIFI_REASON_802_1X_AUTH_FAILED) eap_rejected.store(true);
      console_printf("slate.net: down reason=%u\n", info.wifi_sta_disconnected.reason);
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
      rejoin_wait = wifi.enterprise() ? EAP_REJOIN_FIRST_MS : REJOIN_FIRST_MS;
      restart_wait = RESTART_FIRST_MS;
      rejected_wait = 0;
#ifdef SLATE_MULTI_WIFI
      last_rejoin = -1;
#endif
    }
    was_up = up;
    bool rejected = eap_rejected.exchange(false);
    if (rejected && !join_deadline && mode == "wifi") {
      rejected_wait = rejected_wait ? std::min(rejected_wait * 2, REJECTED_LONGEST_MS) : REJECTED_FIRST_MS;
      wifi_heard_at.store(millis());
      console_printf("slate.net: %s rejected the sign-in; trying again in %lu s\n", wifi.ssid.c_str(),
                    rejected_wait / 1000);
    }
    if (join_deadline && up && WiFi.SSID() == wifi.ssid) {
      join_deadline = 0;
      if (save_wifi()) {
        net_saved = true;
        console_printf("slate.net: saved %s\n", wifi.ssid.c_str());
        ble_setup_status("saved net");
        if (cloud_saved) ble_setup_finish();
      }
    } else if (join_deadline && (rejected || int32_t(millis() - join_deadline) >= 0)) {
      join_deadline = 0;
      console_printf("slate.net: could not join %s%s; kept the previous network\n", wifi.ssid.c_str(),
                    rejected ? ", the network rejected the sign-in" : "");
      ble_setup_status("error wifi join");
      mode = saved_mode;
      wifi = saved_wifi;
      connect_network();
    } else if (!up && mode == "wifi" && wifi.ssid.length() &&
               (join_deadline ? wifi.enterprise() : !ble_setup_active())) {
      unsigned long now = millis();
      unsigned long quiet_wait = std::max(rejoin_wait, rejected_wait);
      bool quiet = now - wifi_heard_at.load() >= quiet_wait;
      String driver = quiet || now - wifi_begun_at >= restart_wait ? driver_ssid() : wifi.ssid;
      WifiRetry retry = wifi_retry({now - wifi_heard_at.load(), now - wifi_begun_at, quiet_wait,
                                    join_deadline ? ULONG_MAX : std::max(restart_wait, rejected_wait),
                                    driver == wifi.ssid});
      if (retry == WifiRetry::reconnect) {
        wifi_heard_at.store(now);
        console_printf("slate.net: rejoining %s after %lu s quiet\n", wifi.ssid.c_str(), rejoin_wait / 1000);
#ifdef SLATE_MULTI_WIFI
        if (join_deadline) WiFi.reconnect();
        else rejoin_wifi();
#else
        WiFi.reconnect();
#endif
        rejoin_wait = std::min(rejoin_wait * 2, REJOIN_LONGEST_MS);
      } else if (retry == WifiRetry::restart) {
        if (driver != wifi.ssid) {
          console_printf("slate.net: Wi-Fi was set to \"%s\", not the saved %s; restarting Wi-Fi\n",
                         driver.c_str(), wifi.ssid.c_str());
        } else {
          console_printf("slate.net: no network for %lu s; restarting Wi-Fi for %s\n",
                         (now - wifi_begun_at) / 1000, wifi.ssid.c_str());
        }
        restart_wait = std::min(restart_wait * 2, RESTART_LONGEST_MS);
        connect_network();
      }
    }
#ifdef SLATE_MULTI_WIFI
    if (connected && !use_ethernet.load() && mode == "wifi" && wifi.ssid.length() && wifi != known[0]) {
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
        if (!configured) console_line("slate.cloud: invalid URL");
      }
      if (configured) socket.poll();
    } else if (connected) {
      socket.disconnect();
    }
    while (xQueueReceive(events, &event, 0) == pdTRUE) {
      if (!connected) continue;
      if (!event.bytes && !event.answer && !event.toggle_live && !event.stop_speech &&
          !event.hang_up) {
        report_state(event.state);
      }
      if (event.answer) {
        answer_approval(event.answer == 1);
      } else if (event.stop_speech) {
        if (active_turn && !recording) {
          send_turn("cancel");
          drop_turn();
        }
        flush_speech();
        console_line("slate.speaker: stopped by the button");
      } else if (event.hang_up) {
        if (live.exchange(false)) {
          flush_speech();
          send_type("hangup");
          console_line("slate.live: hangup");
        }
      } else if (event.toggle_live) {
        flush_speech();
        if (live.exchange(!live.load())) {
          send_type("hangup");
          slate_event(TurnEvent::LIVE_ENDED);
          console_line("slate.live: hangup");
        } else if (slate_get_state() == SLATE_MUTE) {
          live.store(false);
          console_line("slate.live: muted; no call");
        } else {
          if (active_turn) send_turn("cancel");
          drop_turn();
          slate_event(TurnEvent::LIVE_STARTED);
          send_type("live");
          console_line("slate.live: requested");
        }
      } else if (live.load() && !event.bytes) {
        if (event.state == IDLE) {
          flush_speech();
          send_type("hangup");
          live.store(false);
          slate_event(TurnEvent::LIVE_ENDED);
          console_line("slate.live: hangup");
        }
      } else if (event.bytes) {
        if (recording || live.load()) {
          if (socket.sendBIN(event.audio, event.bytes)) {
            mic_sent_at = millis() | 1;
            display_set_mic_live(true);
          } else {
            console_line("slate.cloud: audio send failed");
          }
        }
      } else if (event.state == SLATE_LISTEN) {
        begin_turn();
      } else if (event.state == SLATE_TRANSCRIBE && recording) {
        end_at = millis() + (slate_take_release_tail() ? RELEASE_TAIL_MS : END_TAIL_MS);
      } else if (event.state == SLATE_TRANSCRIBE && !active_turn) {
        console_line("slate.cloud: no recording to send");
        slate_event(TurnEvent::CANCELLED);
      } else if ((event.state == IDLE || event.state == SLATE_MUTE) && active_turn) {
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
      console_line("slate.cloud.error: the cloud stopped answering this turn");
      interrupt_turn("cloud stopped answering");
      send_turn("cancel");
      drop_turn();
      flush_speech();
      slate_event(TurnEvent::FAILED);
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
    static int reported_online = -1;
    int online = !provisioned.load() || ready.load();
    if (online != reported_online) {
      reported_online = online;
      slate_event(online ? TurnEvent::LINK_UP : TurnEvent::LINK_DOWN);
    }
    perf_stack(PerfTask::CLOUD);
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

static void backpressure() {
  static uint32_t last_drop;
  if (millis() - last_drop >= 1000) {
    console_line("slate.cloud: microphone backpressure");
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
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.cloud: audio queue full");
}

#ifdef SLATE_BOARD_S3
static QueueHandle_t frames;
static OpusEncoder* encoder;

static void encode(void*) {
  int16_t frame[MIC_FRAME_SAMPLES];
  uint8_t packet[MIC_FRAME_SAMPLES * sizeof(int16_t)];
  uint32_t record_bytes = 0;
  for (;;) {
    xQueueReceive(frames, frame, portMAX_DELAY);
    int bytes = opus_encode(encoder, frame, MIC_FRAME_SAMPLES, packet, sizeof(packet));
    if (bytes > 0) send_audio(packet, bytes);
    else console_printf("slate.cloud: opus encode failed %d\n", bytes);
    if (++record_bytes == 100) {
      console_printf("slate.cloud: opus %d bytes per 20 ms, stack left %u\n", bytes,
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
    console_line("slate.net: provisioning command too long");
    ble_setup_status("error length");
    return;
  }
  strcpy(command.line, line);
  if (xQueueSend(provisions, &command, 0) != pdTRUE) {
    console_line("slate.net: provisioning queue full");
    ble_setup_status("error busy");
  }
  memset(&command, 0, sizeof(command));
}

void cloud_state(SlateState state) {
  if (!events) return;
  if (!ready.load()) {
    if (state == SLATE_TRANSCRIBE && provisioned.load()) {
      console_line("slate.cloud: offline; recording not sent");
      slate_event(TurnEvent::FAILED);
    }
    return;
  }
  CloudEvent event = {};
  event.state = state;
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.cloud: state queue full");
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
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.approval: queue full");
}

void cloud_stop_speech() {
  if (!events) return;
  CloudEvent event = {};
  event.stop_speech = true;
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.speaker: stop queue full");
}

void cloud_hang_up() {
  if (!events) return;
  CloudEvent event = {};
  event.hang_up = true;
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.live: control queue full");
}

void cloud_toggle_live() {
  if (!ready.load()) {
    console_line("slate.live: cloud disconnected");
    return;
  }
  CloudEvent event = {};
  event.toggle_live = true;
  if (xQueueSend(events, &event, 0) != pdTRUE) console_line("slate.live: control queue full");
}

bool cloud_live() { return live.load(); }

bool cloud_recording() { return recording.load(); }

void cloud_health(JsonDocument& receipt) {
  receipt["network"] = network_up.load();
  receipt["cloud"] = ready.load();
  if (!use_ethernet.load() && WiFi.status() == WL_CONNECTED) receipt["rssi"] = WiFi.RSSI();
  else receipt["rssi"] = nullptr;
}
