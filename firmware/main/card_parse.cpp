#include "card_parse.h"
#include <cstdio>
#include <cstring>
#include "tft_assets.h"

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

  bool points(JsonVariantConst value, const char* field, size_t low, size_t high, uint16_t* out,
              uint8_t& count, bool required) {
    count = 0;
    if (value.isNull()) return required ? fail(field, "is missing") : true;
    if (!value.is<JsonArrayConst>()) return fail(field, "is not a list");
    JsonArrayConst list = value.as<JsonArrayConst>();
    if (list.size() < low || list.size() > high) return fail(field, "has the wrong number of points");
    for (JsonVariantConst point : list) {
      if (!point.is<int32_t>() || point.is<bool>()) return fail(field, "has a point that is not an integer");
      int32_t given = point.as<int32_t>();
      if (given < 0 || given > 1000) return fail(field, "has a point out of range");
      out[count++] = uint16_t(given);
    }
    return true;
  }

  bool color(JsonVariantConst value, const char* field, uint16_t& out, bool& colored) {
    char hex[7];
    colored = false;
    out = 0;
    if (!text(value, field, 6, hex, sizeof(hex), false)) return false;
    if (!hex[0]) return true;
    if (std::strlen(hex) != 6) return fail(field, "is not a hex color");
    uint32_t rgb = 0;
    for (int i = 0; i < 6; ++i) {
      char ch = hex[i];
      int digit = ch >= '0' && ch <= '9' ? ch - '0'
                  : ch >= 'a' && ch <= 'f' ? ch - 'a' + 10
                  : ch >= 'A' && ch <= 'F' ? ch - 'A' + 10 : -1;
      if (digit < 0) return fail(field, "is not a hex color");
      rgb = rgb * 16 + uint32_t(digit);
    }
    out = uint16_t(((rgb >> 19) << 11) | (((rgb >> 10) & 63) << 5) | ((rgb >> 3) & 31));
    colored = true;
    return true;
  }

  bool flag(JsonVariantConst value, const char* field, bool& out) {
    out = false;
    if (value.isNull()) return true;
    if (!value.is<bool>()) return fail(field, "is not a boolean");
    out = value.as<bool>();
    return true;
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
const char* const KINDS[] = {"answer", "weather", "list", "timer", "task", "confirm",
                             "chart", "stat", "score", "table", "image"};
const char* const VIZ_TONES[] = {"up", "down", "flat", "info", "accent"};
const char* const STYLES[] = {"line", "area", "bar"};
const char* const SIDES[] = {"home", "away"};
const char* const EVENT_KINDS[] = {"goal", "penalty", "own_goal", "red_card"};
const char* const ALIGNS[] = {"left", "right"};
const char* const LAYOUTS[] = {"photo", "art"};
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

bool tone(Check& c, JsonVariantConst value, const char* field, VizTone& out, bool* toned = nullptr) {
  uint8_t index;
  bool ok = c.choice(value, field, VIZ_TONES, 5, index, false, uint8_t(VizTone::FLAT));
  out = VizTone(index);
  if (toned) *toned = !value.isNull();
  return ok;
}

bool icon(Check& c, JsonVariantConst value, uint8_t& out) {
  uint8_t index;
  bool ok = c.choice(value, "icon", TFT_MATERIAL_NAMES, TFT_MATERIAL_COUNT, index, false, ICON_NONE);
  out = value.isNull() ? ICON_NONE : index;
  return ok;
}

bool ticks(Check& c, JsonVariantConst value, const char* field, size_t limit, size_t text_limit,
           CardTick* out, uint8_t& count) {
  count = 0;
  if (!c.list(value, field, limit, false)) return false;
  for (JsonVariantConst tick : value.as<JsonArrayConst>()) {
    CardTick& t = out[count++];
    long at;
    c.number(tick["at"], field, 0, 1000, at, true);
    t.at = uint16_t(at);
    c.text(tick["text"], field, text_limit, t.text, sizeof(t.text), true);
  }
  return c.ok;
}

void parse_chart(Check& c, JsonVariantConst data, CardChart& k) {
  c.text(data["label"], "label", k.label);
  c.text(data["value"], "value", k.value);
  c.text(data["change"], "change", k.change);
  tone(c, data["tone"], "tone", k.tone);
  icon(c, data["icon"], k.icon);
  uint8_t style;
  c.choice(data["style"], "style", STYLES, 3, style, false);
  k.style = ChartStyle(style);
  const bool bar = k.style == ChartStyle::BAR;
  k.highlight = -1;
  k.base = -1;
  if (c.list(data["series"], "series", CHART_SERIES, true)) {
    JsonArrayConst series = data["series"].as<JsonArrayConst>();
    if (!series.size()) c.fail("series", "is empty");
    if (bar && series.size() > 1) c.fail("series", "has too many entries");
    for (JsonVariantConst entry : series) {
      if (k.series_count == CHART_SERIES) break;
      CardSeries& s = k.series[k.series_count++];
      c.points(entry["points"], "points", bar ? 1 : 2, bar ? 24 : CHART_POINTS, s.points, s.count, true);
      tone(c, entry["tone"], "series.tone", s.tone, &s.toned);
    }
  }
  long number;
  if (bar) {
    c.number(data["highlight"], "highlight", 0, 23, number, false, -1);
    k.highlight = int16_t(number);
  }
  c.number(data["base"], "base", 0, 1000, number, false, -1);
  k.base = int16_t(number);
  ticks(c, data["y"], "y", 4, 8, k.y, k.y_count);
  ticks(c, data["x"], "x", 6, 6, k.x, k.x_count);
  c.text(data["source"], "source", k.source);
}

void parse_stat(Check& c, JsonVariantConst data, CardStat& k) {
  c.text(data["label"], "label", k.label);
  c.text(data["value"], "value", k.value, true);
  c.text(data["change"], "change", k.change);
  tone(c, data["tone"], "tone", k.tone);
  icon(c, data["icon"], k.icon);
  c.text(data["sub"], "sub", k.sub);
  c.points(data["spark"], "spark", 2, STAT_POINTS, k.spark, k.spark_count, false);
  c.text(data["source"], "source", k.source);
}

void parse_side(Check& c, JsonVariantConst value, const char* field, CardSide& side) {
  side.score = -1;
  if (!value.is<JsonObjectConst>()) {
    c.fail(field, "is not an object");
    return;
  }
  c.text(value["name"], field, side.name, true);
  c.text(value["abbr"], field, side.abbr, true);
  long score;
  c.number(value["score"], field, 0, 999, score, false, -1);
  side.score = int16_t(score);
  c.color(value["color"], field, side.color, side.colored);
}

void parse_score(Check& c, JsonVariantConst data, CardScore& k) {
  c.text(data["league"], "league", k.league);
  icon(c, data["icon"], k.icon);
  c.text(data["status"], "status", k.status, true);
  c.flag(data["live"], "live", k.live);
  parse_side(c, data["home"], "home", k.home);
  parse_side(c, data["away"], "away", k.away);
  if (c.list(data["events"], "events", SCORE_EVENTS, false)) {
    for (JsonVariantConst event : data["events"].as<JsonArrayConst>()) {
      CardEvent& e = k.events[k.event_count++];
      uint8_t index;
      c.choice(event["side"], "events.side", SIDES, 2, index, true);
      e.side = Side(index);
      c.text(event["text"], "events.text", e.text, true);
      c.choice(event["kind"], "events.kind", EVENT_KINDS, 4, index, false);
      e.kind = EventKind(index);
    }
  }
  c.text(data["note"], "note", k.note);
  c.text(data["source"], "source", k.source);
}

void parse_table(Check& c, JsonVariantConst data, CardTable& k) {
  c.text(data["label"], "label", k.label);
  icon(c, data["icon"], k.icon);
  if (c.list(data["columns"], "columns", TABLE_COLUMNS, true)) {
    if (!data["columns"].size()) c.fail("columns", "is empty");
    for (JsonVariantConst column : data["columns"].as<JsonArrayConst>()) {
      CardColumn& col = k.columns[k.column_count++];
      c.text(column["text"], "columns.text", col.text);
      uint8_t align;
      c.choice(column["align"], "columns.align", ALIGNS, 2, align, false, 1);
      col.left = align == 0;
    }
  }
  if (c.list(data["rows"], "rows", TABLE_ROWS, true)) {
    if (!data["rows"].size()) c.fail("rows", "is empty");
    for (JsonVariantConst entry : data["rows"].as<JsonArrayConst>()) {
      CardRow& row = k.rows[k.row_count++];
      JsonVariantConst cells = entry["cells"];
      if (!cells.is<JsonArrayConst>() || cells.size() != k.column_count) {
        c.fail("rows.cells", "does not match columns");
        continue;
      }
      unsigned j = 0;
      for (JsonVariantConst cell : cells.as<JsonArrayConst>()) {
        c.text(cell, "rows.cells", 16, row.cells[j], sizeof(row.cells[j]), true);
        ++j;
      }
      tone(c, entry["tone"], "rows.tone", row.tone, &row.toned);
      c.color(entry["color"], "rows.color", row.color, row.colored);
      c.points(entry["spark"], "spark", 2, ROW_POINTS, row.spark, row.spark_count, false);
      c.flag(entry["mark"], "rows.mark", row.mark);
    }
  }
  c.text(data["source"], "source", k.source);
}

bool bitmap_id(const char* id) {
  size_t size = std::strlen(id);
  if (!size || size > 16) return false;
  for (size_t i = 0; i < size; ++i) {
    char ch = id[i];
    bool ok = (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') ||
              ch == '_' || ch == '-';
    if (!ok) return false;
  }
  return true;
}

void parse_image(Check& c, JsonVariantConst data, CardImage& k) {
  uint8_t layout;
  c.choice(data["layout"], "layout", LAYOUTS, 2, layout, false);
  k.layout = ImageLayout(layout);
  c.text(data["title"], "title", k.title);
  c.text(data["caption"], "caption", k.caption);
  c.text(data["source"], "source", k.source);
  k.clear = -1;
  JsonVariantConst bitmap = data["bitmap"];
  if (!bitmap.is<JsonObjectConst>()) {
    c.fail("bitmap", "is not an object");
    return;
  }
  JsonVariantConst id = bitmap["id"];
  if (!id.is<const char*>() || id.as<JsonString>().size() > 16 ||
      id.as<JsonString>().size() != std::strlen(id.as<const char*>()) ||
      !bitmap_id(id.as<const char*>())) {
    c.fail("bitmap.id", "is not a valid id");
    return;
  }
  std::strcpy(k.id, id.as<const char*>());
  long w, h, frames, fps, scale, colors, bytes, clear;
  c.number(bitmap["w"], "bitmap.w", 1, IMAGE_W, w, true);
  c.number(bitmap["h"], "bitmap.h", 1, IMAGE_H, h, true);
  c.number(bitmap["frames"], "bitmap.frames", 1, IMAGE_FRAMES, frames, false, 1);
  c.number(bitmap["fps"], "bitmap.fps", 1, 12, fps, false, 4);
  c.number(bitmap["scale"], "bitmap.scale", 1, 8, scale, false, 1);
  c.number(bitmap["colors"], "bitmap.colors", 1, 256, colors, true);
  c.number(bitmap["bytes"], "bitmap.bytes", 1, IMAGE_BYTES, bytes, true);
  JsonVariantConst crc = bitmap["crc"];
  if (!crc.is<uint32_t>() || crc.is<bool>()) c.fail("bitmap.crc", "is not a 32-bit checksum");
  else k.crc = crc.as<uint32_t>();
  c.number(bitmap["clear"], "bitmap.clear", 0, 255, clear, false, -1);
  if (!c.ok) return;
  if (unsigned(w * h * frames) > IMAGE_PIXELS) c.fail("bitmap", "has too many pixels");
  else if (w * scale > IMAGE_W || h * scale > IMAGE_H) c.fail("bitmap.scale", "makes it too big");
  k.w = uint16_t(w);
  k.h = uint16_t(h);
  k.frames = uint8_t(frames);
  k.fps = uint8_t(fps);
  k.scale = uint8_t(scale);
  k.colors = uint16_t(colors);
  k.bytes = uint16_t(bytes);
  k.clear = int16_t(clear);
}

}

size_t card_frame_limit(JsonVariantConst message) {
  JsonVariantConst kind = message["kind"];
  if (kind.is<const char*>()) {
    for (size_t i = 6; i < 11; ++i) {
      if (!std::strcmp(kind.as<const char*>(), KINDS[i])) return VISUAL_FRAME_LIMIT;
    }
  }
  return CARD_FRAME_LIMIT;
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
  if (!c.choice(message["kind"], "kind", KINDS, 11, kind, true)) return CardVerdict::REJECT;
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
    case 6:
      card.kind = CardKind::CHART;
      parse_chart(c, data, card.chart);
      break;
    case 7:
      card.kind = CardKind::STAT;
      parse_stat(c, data, card.stat);
      break;
    case 8:
      card.kind = CardKind::SCORE;
      parse_score(c, data, card.score);
      break;
    case 9:
      card.kind = CardKind::TABLE;
      parse_table(c, data, card.table);
      break;
    case 10:
      card.kind = CardKind::IMAGE;
      parse_image(c, data, card.image);
      break;
    case 5: {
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
