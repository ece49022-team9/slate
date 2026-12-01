#include "card_parse.h"
#include <cstdio>
#include <cstring>

namespace {

struct Check {
  char* why;
  size_t size;
  bool ok = true;

  bool fail(const char* field, const char* problem) {
    if (ok) std::snprintf(why, size, "%s %s", field, problem);
    ok = false;
    return false;
  }

  bool text(JsonVariantConst value, const char* field, size_t limit, char* out, size_t out_size,
            bool required) {
    out[0] = 0;
    if (value.isNull()) return required ? fail(field, "is missing") : true;
    if (!value.is<const char*>()) return fail(field, "is not a string");
    JsonString given = value.as<JsonString>();
    if (given.size() > limit) return fail(field, "is too long");
    if (given.size() != std::strlen(given.c_str())) return fail(field, "has a NUL");
    for (size_t i = 0; i < given.size(); ++i) {
      char ch = given.c_str()[i];
      if (ch < 32 || ch > 126) return fail(field, "is not printable ASCII");
    }
    if (given.size() + 1 > out_size) return fail(field, "does not fit");
    std::memcpy(out, given.c_str(), given.size());
    out[given.size()] = 0;
    return true;
  }

  template <size_t N>
  bool text(JsonVariantConst value, const char* field, char (&out)[N], bool required = false) {
    return text(value, field, N - 1, out, N, required);
  }

  bool number(JsonVariantConst value, const char* field, long low, long high, long& out,
              bool required, long fallback = 0) {
    out = fallback;
    if (value.isNull()) return required ? fail(field, "is missing") : true;
    if (!value.is<int32_t>() || value.is<bool>()) return fail(field, "is not an integer");
    long given = long(value.as<int32_t>());
    if (given < low || given > high) return fail(field, "is out of range");
    out = given;
    return true;
  }

  bool choice(JsonVariantConst value, const char* field, const char* const* names, size_t count,
              uint8_t& out, bool required, uint8_t fallback = 0) {
    out = fallback;
    if (value.isNull()) return required ? fail(field, "is missing") : true;
    if (!value.is<const char*>()) return fail(field, "is not a string");
    const char* given = value.as<const char*>();
    for (size_t i = 0; i < count; ++i) {
      if (!std::strcmp(given, names[i])) {
        out = uint8_t(i);
        return true;
      }
    }
    return fail(field, "is not a known value");
  }

  bool list(JsonVariantConst value, const char* field, size_t limit, bool required) {
    if (value.isNull()) return required ? fail(field, "is missing") : true;
    if (!value.is<JsonArrayConst>()) return fail(field, "is not a list");
    if (value.size() > limit) return fail(field, "has too many entries");
    for (JsonVariantConst entry : value.as<JsonArrayConst>()) {
      if (!entry.is<JsonObjectConst>()) return fail(field, "has an entry that is not an object");
    }
    return true;
  }
};

const char* const SKIES[] = {"clear", "partly_cloudy", "cloudy", "rain",
                             "snow", "storm", "fog", "night"};
const char* const TONES[] = {"info", "ok", "warn"};
const char* const STEPS[] = {"done", "active", "todo"};
const char* const KINDS[] = {"answer", "weather", "list", "timer", "task", "confirm"};
constexpr long TEMP_LOW = -99;
constexpr long TEMP_HIGH = 199;

bool sky(Check& c, JsonVariantConst value, const char* field, Sky& out, bool required) {
  uint8_t index;
  bool ok = c.choice(value, field, SKIES, 8, index, required, uint8_t(Sky::CLOUDY));
  out = Sky(index);
  return ok;
}

bool temp(Check& c, JsonVariantConst value, const char* field, int16_t& out, bool required) {
  long given;
  bool ok = c.number(value, field, TEMP_LOW, TEMP_HIGH, given, required);
  out = int16_t(given);
  return ok;
}

}

bool label_parse(JsonVariantConst value, size_t limit, char* out, size_t out_size) {
  char why[8];
  Check c{why, sizeof(why)};
  return c.text(value, "label", limit, out, out_size, true);
}

CardVerdict card_parse(JsonVariantConst message, DisplayCard& card, char* why, size_t why_size) {
  Check c{why, why_size};
  why[0] = 0;
  card = DisplayCard{};
  uint8_t kind;
  if (!c.choice(message["kind"], "kind", KINDS, 6, kind, true)) return CardVerdict::REJECT;
  long ttl;
  c.number(message["ttl_s"], "ttl_s", 1, 3600, ttl, false, 60);
  card.ttl_s = uint16_t(ttl);
  JsonVariantConst data = message["data"];
  if (!data.is<JsonObjectConst>()) {
    c.fail("data", "is not an object");
    return CardVerdict::REJECT;
  }
  switch (kind) {
    case 0: {
      card.kind = CardKind::ANSWER;
      CardAnswer& a = card.answer;
      c.text(data["label"], "label", a.label);
      c.text(data["value"], "value", a.value, true);
      c.text(data["sub"], "sub", a.sub);
      c.text(data["title"], "title", a.title);
      c.text(data["source"], "source", a.source);
      break;
    }
    case 1: {
      card.kind = CardKind::WEATHER;
      CardWeather& w = card.weather;
      c.text(data["place"], "place", w.place, true);
      temp(c, data["temp"], "temp", w.temp, true);
      sky(c, data["sky"], "sky", w.sky, true);
      c.text(data["text"], "text", w.text);
      temp(c, data["high"], "high", w.high, true);
      temp(c, data["low"], "low", w.low, true);
      if (c.list(data["hours"], "hours", 4, false)) {
        for (JsonVariantConst hour : data["hours"].as<JsonArrayConst>()) {
          CardHour& h = w.hour[w.hours++];
          c.text(hour["at"], "hours.at", h.at, true);
          sky(c, hour["sky"], "hours.sky", h.sky, true);
          temp(c, hour["temp"], "hours.temp", h.temp, true);
        }
      }
      break;
    }
    case 2: {
      card.kind = CardKind::LIST;
      CardList& l = card.list;
      c.text(data["label"], "label", l.label);
      if (c.list(data["items"], "items", 3, true)) {
        if (!data["items"].size()) c.fail("items", "is empty");
        for (JsonVariantConst item : data["items"].as<JsonArrayConst>()) {
          CardItem& i = l.items[l.count++];
          c.text(item["lead"], "items.lead", i.lead);
          c.text(item["title"], "items.title", i.title, true);
          c.text(item["sub"], "items.sub", i.sub);
          uint8_t tone;
          c.choice(item["tone"], "items.tone", TONES, 3, tone, false);
          i.tone = Tone(tone);
        }
      }
      break;
    }
    case 3: {
      card.kind = CardKind::TIMER;
      JsonVariantConst cancel = data["cancel"];
      if (!cancel.isNull()) {
        if (!cancel.is<bool>() || !cancel.as<bool>()) c.fail("cancel", "is not true");
        return c.ok ? CardVerdict::CANCEL_TIMER : CardVerdict::REJECT;
      }
      CardTimer& t = card.timer;
      long total, remaining;
      c.text(data["label"], "label", t.label);
      c.number(data["total_s"], "total_s", 1, 86400, total, true);
      c.number(data["remaining_s"], "remaining_s", 1, 86400, remaining, true);
      if (c.ok && remaining > total) c.fail("remaining_s", "is more than total_s");
      t.total_s = uint32_t(total);
      t.remaining_s = uint32_t(remaining);
      c.text(data["rings_at"], "rings_at", t.rings_at);
      break;
    }
    case 4: {
      card.kind = CardKind::TASK;
      CardTask& t = card.task;
      c.text(data["task_id"], "task_id", t.task_id, true);
      c.text(data["title"], "title", t.title, true);
      c.text(data["since"], "since", t.since);
      if (c.list(data["steps"], "steps", 3, false)) {
        for (JsonVariantConst step : data["steps"].as<JsonArrayConst>()) {
          CardStep& s = t.steps[t.count++];
          c.text(step["text"], "steps.text", s.text, true);
          uint8_t state;
          c.choice(step["state"], "steps.state", STEPS, 3, state, true);
          s.state = StepState(state);
        }
      }
      break;
    }
    default: {
      card.kind = CardKind::CONFIRM;
      CardConfirm& k = card.confirm;
      long expires;
      c.text(data["action"], "action", k.action, true);
      c.text(data["to"], "to", k.to, true);
      c.text(data["body"], "body", k.body, true);
      c.number(data["expires_in_s"], "expires_in_s", 1, 120, expires, true);
      k.expires_in_s = uint16_t(expires);
      break;
    }
  }
  return c.ok ? CardVerdict::SHOW : CardVerdict::REJECT;
}

bool glance_parse(JsonVariantConst message, GlanceUpdate& update, char* why, size_t why_size) {
  Check c{why, why_size};
  why[0] = 0;
  update = GlanceUpdate{};
  long ttl;
  c.number(message["ttl_s"], "ttl_s", 60, 86400, ttl, false, 1800);
  update.ttl_s = uint32_t(ttl);
  c.text(message["tz"], "tz", update.tz);
  JsonVariantConst weather = message["weather"];
  if (!weather.isNull()) {
    if (!weather.is<JsonObjectConst>()) {
      c.fail("weather", "is not an object");
    } else {
      update.glance.weather = true;
      temp(c, weather["temp"], "weather.temp", update.glance.temp, true);
      sky(c, weather["sky"], "weather.sky", update.glance.sky, true);
      c.text(weather["text"], "weather.text", update.glance.text);
    }
  }
  JsonVariantConst next = message["next"];
  if (!next.isNull()) {
    if (!next.is<JsonObjectConst>()) {
      c.fail("next", "is not an object");
    } else {
      update.glance.next = true;
      c.text(next["at"], "next.at", update.glance.at, true);
      c.text(next["title"], "next.title", update.glance.title, true);
    }
  }
  return c.ok;
}
