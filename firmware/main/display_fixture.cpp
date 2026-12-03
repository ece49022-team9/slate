#include <ArduinoJson.h>
#include <cstdio>
#include <cstring>
#include "bitmap.h"
#include "card_parse.h"
#include "display.h"
#include "display_card.h"
#include "display_fixture.h"
#include "display_tft.h"

static void copy(char* target, size_t size, JsonVariantConst value) {
  const char* text = value | "";
  std::strncpy(target, text, size - 1);
  target[size - 1] = 0;
}

static Sky sky_of(const char* name) {
  static const char* const names[] = {"clear", "partly_cloudy", "cloudy", "rain",
                                      "snow", "storm", "fog", "night"};
  for (unsigned i = 0; i < 8; ++i) {
    if (!std::strcmp(name, names[i])) return Sky(i);
  }
  return Sky::CLEAR;
}

static LinkStatus link_of(const char* name) {
  if (!std::strcmp(name, "no_wifi")) return LinkStatus::NO_WIFI;
  if (!std::strcmp(name, "no_cloud")) return LinkStatus::NO_CLOUD;
  return LinkStatus::ONLINE;
}

static TurnOutcome outcome_of(const char* name) {
  if (!std::strcmp(name, "completed")) return TurnOutcome::COMPLETED;
  if (!std::strcmp(name, "unsuccessful")) return TurnOutcome::UNSUCCESSFUL;
  if (!std::strcmp(name, "unable_to_continue")) return TurnOutcome::UNABLE_TO_CONTINUE;
  if (!std::strcmp(name, "interrupted")) return TurnOutcome::INTERRUPTED;
  return TurnOutcome::NONE;
}

static DisplayHint hint_of(const char* name) {
  if (!std::strcmp(name, "hold_to_talk")) return DisplayHint::HOLD_TO_TALK;
  if (!std::strcmp(name, "double_to_unmute")) return DisplayHint::DOUBLE_TO_UNMUTE;
  if (!std::strcmp(name, "offline")) return DisplayHint::OFFLINE;
  if (!std::strcmp(name, "power_off")) return DisplayHint::POWER_OFF;
  if (!std::strcmp(name, "not_approved")) return DisplayHint::NOT_APPROVED;
  if (!std::strcmp(name, "release_to_approve")) return DisplayHint::RELEASE_TO_APPROVE;
  if (!std::strcmp(name, "setup")) return DisplayHint::SETUP;
  return DisplayHint::NONE;
}

static bool visual_of(JsonVariantConst data, DisplayCard& card) {
  static const char* const kinds[] = {"chart", "stat", "score", "table", "image"};
  const char* kind = data["kind"] | "";
  bool visual = false;
  for (const char* name : kinds) visual |= !std::strcmp(kind, name);
  if (!visual) return false;
  JsonDocument message;
  message["kind"] = kind;
  message["ttl_s"] = data["ttl_s"] | 60;
  JsonObject fields = message["data"].to<JsonObject>();
  for (JsonPairConst pair : data.as<JsonObjectConst>()) {
    if (std::strcmp(pair.key().c_str(), "kind") && std::strcmp(pair.key().c_str(), "elapsed_ms")) {
      fields[pair.key()] = pair.value();
    }
  }
  char why[64];
  card = DisplayCard{};
  if (card_parse(message.as<JsonVariantConst>(), card, why, sizeof(why)) != CardVerdict::SHOW) {
    std::fprintf(stderr, "slate.display.fixture: rejected a %s card: %s\n", kind, why);
    card = DisplayCard{};
    return true;
  }
  if (card.kind == CardKind::IMAGE && !bitmap_attach(card.image, why, sizeof(why))) {
    std::fprintf(stderr, "slate.display.fixture: dropped an image card: %s\n", why);
  }
  return true;
}

static DisplayCard card_of(JsonVariantConst data) {
  DisplayCard card{};
  if (visual_of(data, card)) return card;
  const char* kind = data["kind"] | "";
  card.ttl_s = data["ttl_s"] | 0;
  if (!std::strcmp(kind, "answer")) {
    card.kind = CardKind::ANSWER;
    copy(card.answer.label, sizeof(card.answer.label), data["label"]);
    copy(card.answer.value, sizeof(card.answer.value), data["value"]);
    copy(card.answer.sub, sizeof(card.answer.sub), data["sub"]);
    copy(card.answer.title, sizeof(card.answer.title), data["title"]);
    copy(card.answer.source, sizeof(card.answer.source), data["source"]);
  } else if (!std::strcmp(kind, "weather")) {
    card.kind = CardKind::WEATHER;
    CardWeather& w = card.weather;
    copy(w.place, sizeof(w.place), data["place"]);
    w.temp = data["temp"] | 0;
    w.sky = sky_of(data["sky"] | "");
    copy(w.text, sizeof(w.text), data["text"]);
    w.high = data["high"] | 0;
    w.low = data["low"] | 0;
    for (JsonVariantConst hour : data["hours"].as<JsonArrayConst>()) {
      if (w.hours == 4) break;
      CardHour& h = w.hour[w.hours++];
      copy(h.at, sizeof(h.at), hour["at"]);
      h.sky = sky_of(hour["sky"] | "");
      h.temp = hour["temp"] | 0;
    }
  } else if (!std::strcmp(kind, "list")) {
    card.kind = CardKind::LIST;
    copy(card.list.label, sizeof(card.list.label), data["label"]);
    for (JsonVariantConst item : data["items"].as<JsonArrayConst>()) {
      if (card.list.count == 3) break;
      CardItem& i = card.list.items[card.list.count++];
      copy(i.lead, sizeof(i.lead), item["lead"]);
      copy(i.title, sizeof(i.title), item["title"]);
      copy(i.sub, sizeof(i.sub), item["sub"]);
      const char* tone = item["tone"] | "info";
      i.tone = !std::strcmp(tone, "ok") ? Tone::OK : !std::strcmp(tone, "warn") ? Tone::WARN : Tone::INFO;
    }
  } else if (!std::strcmp(kind, "timer")) {
    card.kind = CardKind::TIMER;
    copy(card.timer.label, sizeof(card.timer.label), data["label"]);
    card.timer.total_s = data["total_s"] | 0;
    card.timer.remaining_s = data["remaining_s"] | 0;
    copy(card.timer.rings_at, sizeof(card.timer.rings_at), data["rings_at"]);
  } else if (!std::strcmp(kind, "task")) {
    card.kind = CardKind::TASK;
    copy(card.task.task_id, sizeof(card.task.task_id), data["task_id"]);
    copy(card.task.title, sizeof(card.task.title), data["title"]);
    copy(card.task.since, sizeof(card.task.since), data["since"]);
    for (JsonVariantConst step : data["steps"].as<JsonArrayConst>()) {
      if (card.task.count == 3) break;
      CardStep& s = card.task.steps[card.task.count++];
      copy(s.text, sizeof(s.text), step["text"]);
      const char* state = step["state"] | "todo";
      s.state = !std::strcmp(state, "done") ? StepState::DONE
                : !std::strcmp(state, "active") ? StepState::ACTIVE : StepState::TODO;
    }
  } else if (!std::strcmp(kind, "confirm")) {
    card.kind = CardKind::CONFIRM;
    copy(card.confirm.action, sizeof(card.confirm.action), data["action"]);
    copy(card.confirm.to, sizeof(card.confirm.to), data["to"]);
    copy(card.confirm.body, sizeof(card.confirm.body), data["body"]);
    card.confirm.expires_in_s = data["expires_in_s"] | 120;
  }
  return card;
}

void display_fixture(JsonDocument& doc) {
  const uint32_t now = doc["ms"] | 1000000u;
  display_pin_ms(now);
  display_clear();
  display_clear_card();
  display_cancel_timer();
  display_set_tasks(0);
  display_set_state(SlateState(doc["state"] | 0));
  display_pin_link(int(link_of(doc["link"] | "online")));
  display_set_link(link_of(doc["link"] | "online"));
  display_set_mic_live(doc["mic_live"] | false);
  display_set_approval(doc["approval"] | false);
  display_set_approval_voice(doc["approval_voice"] | false);
  if (doc["color"].is<uint32_t>()) display_set_orb(doc["color"].as<uint32_t>(), doc["radius"] | 27.0f);

  display_set_pairing(doc["pairing"].is<int>() ? doc["pairing"].as<int>() : -1);
  display_set_live(doc["live"] | "");
  display_set_asked(doc["asked"] | "");
  DisplayDevice device{int8_t(doc["wifi"] | 3), int8_t(doc["battery"] | -1), doc["charging"] | false};
  display_set_device(device);
  display_pin_device(true, device);
  display_pin_clock(doc["epoch"].is<int64_t>() ? doc["epoch"].as<int64_t>() : -2);
  display_set_glance(DisplayGlance{}, 0);
  display_pin_level(doc["level"] | 0);
  if (doc["eye_since"].is<int>()) {
    display_pin_eyes(doc["eye_since"].as<int>(), display_expression_index(doc["eye_from"] | ""));
  } else {
    display_pin_eyes(-1, -1);
  }
  display_set_expression(display_expression_index(doc["expression"] | ""));
  DisplayOutcomeText text{};
  JsonVariantConst outcome = doc["outcome"];
  copy(text.label, sizeof(text.label), outcome["label"]);
  copy(text.title, sizeof(text.title), outcome["title"]);
  copy(text.detail, sizeof(text.detail), outcome["detail"]);
  copy(text.footer, sizeof(text.footer), outcome["footer"]);
  text.verified = outcome["verified"] | false;
  display_set_outcome_text(text);
  if (doc["timer"].is<JsonObjectConst>()) {
    JsonDocument timer;
    timer.set(doc["timer"]);
    timer["kind"] = "timer";
    display_set_card(card_of(timer.as<JsonVariantConst>()));
    if (!doc["card"].is<JsonObjectConst>()) display_clear_card();
  }
  if (doc["glance"].is<JsonObjectConst>()) {
    DisplayGlance glance{};
    JsonVariantConst weather = doc["glance"]["weather"];
    if (weather.is<JsonObjectConst>()) {
      glance.weather = true;
      glance.temp = weather["temp"] | 0;
      glance.sky = sky_of(weather["sky"] | "");
      copy(glance.text, sizeof(glance.text), weather["text"]);
    }
    JsonVariantConst next = doc["glance"]["next"];
    if (next.is<JsonObjectConst>()) {
      glance.next = true;
      copy(glance.at, sizeof(glance.at), next["at"]);
      copy(glance.title, sizeof(glance.title), next["title"]);
    }
    display_set_glance(glance, doc["glance"]["ttl_s"] | 1800u);
  }
  const char* content = doc["content"] | "";
  if (!std::strcmp(content, "card") && doc["card"].is<JsonObjectConst>()) {
    const char* kind = doc["card"]["kind"] | "";
    if (std::strcmp(kind, "timer")) {
      DisplayCard card = card_of(doc["card"]);
      if (card.kind == CardKind::CONFIRM) {
        uint32_t remaining = doc["card"]["remaining_s"] | 120u;
        display_pin_ms(int64_t(now) - int64_t(card.confirm.expires_in_s - remaining) * 1000);
      }
      if (doc["card"]["elapsed_ms"].is<uint32_t>()) {
        display_pin_ms(int64_t(now) - doc["card"]["elapsed_ms"].as<uint32_t>());
      }
      display_set_card(card);
      display_pin_ms(now);
    }
  }
  if (doc["tasks"].is<int>()) display_set_tasks(uint8_t(doc["tasks"].as<int>()));
  const bool noted = !std::strcmp(content, "note") || (doc["approval"] | false);
  display_set_text(noted ? (doc["note"] | "") : "");
  display_set_outcome(outcome_of(outcome["kind"] | "none"));
  display_pin_ms(int64_t(now) - int64_t(doc["follow_elapsed"] | 0));
  display_set_follow(doc["follow_ms"] | 0u);
  display_pin_ms(int64_t(now) - int64_t(doc["hint_elapsed"] | 0));
  display_set_hint(hint_of(doc["hint"] | ""));
  display_pin_ms(now);
}
