#include <Arduino.h>
#include <ArduinoJson.h>
#include <algorithm>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "console.h"
#include "device_command.h"
#include "cloud.h"
#include "display.h"
#include "slate_state.h"

namespace {
enum class Operation : uint8_t { STATUS, ORB, TEXT };

struct Command {
  Operation operation;
  uint32_t color;
  float radius;
  char text[SCREEN_TEXT_MAX + 1];
};

constexpr const char* OPERATION_NAMES[] = {"get_status", "set_orb", "show_text"};

bool lower_hex(const char* text, size_t length) {
  if (!text || strlen(text) != length) return false;
  for (size_t i = 0; i < length; ++i) {
    if (!((text[i] >= '0' && text[i] <= '9') || (text[i] >= 'a' && text[i] <= 'f'))) return false;
  }
  return true;
}

const char* plain(JsonVariantConst value) {
  if (!value.is<const char*>()) return nullptr;
  JsonString text = value.as<JsonString>();
  return text.size() == strlen(text.c_str()) ? text.c_str() : nullptr;
}

bool hex_digit(char value) {
  return (value >= '0' && value <= '9') || (value >= 'a' && value <= 'f') ||
         (value >= 'A' && value <= 'F');
}

bool find_operation(const char* name, Operation& operation) {
  for (size_t i = 0; i < sizeof(OPERATION_NAMES) / sizeof(OPERATION_NAMES[0]); ++i) {
    if (!strcmp(name, OPERATION_NAMES[i])) {
      operation = static_cast<Operation>(i);
      return true;
    }
  }
  return false;
}

bool only_keys(JsonObjectConst object, const char* first, const char* second) {
  for (JsonPairConst pair : object) {
    const char* key = pair.key().c_str();
    if (!(first && !strcmp(key, first)) && !(second && !strcmp(key, second))) return false;
  }
  return true;
}

bool screen_text(JsonVariantConst value, char* out) {
  if (!value.is<const char*>()) return false;
  JsonString text = value.as<JsonString>();
  if (text.size() > SCREEN_TEXT_MAX) return false;
  for (size_t i = 0; i < text.size(); ++i) {
    char c = text.c_str()[i];
    if (c < 32 || c > 126) return false;
    out[i] = c;
  }
  out[text.size()] = 0;
  return true;
}

bool orb_values(const char* hex, JsonVariantConst radius, Command& command) {
  if (!hex || strlen(hex) != 7 || hex[0] != '#') return false;
  for (size_t i = 1; i < 7; ++i) {
    if (!hex_digit(hex[i])) return false;
  }
  if (radius.is<bool>() || !radius.is<double>()) return false;
  double value = radius.as<double>();
  if (!isfinite(value) || value < 10 || value > 45) return false;
  command.color = strtoul(hex + 1, nullptr, 16);
  command.radius = float(value);
  return true;
}

CommandError parse_arguments(JsonVariantConst arguments, Command& command) {
  if (!arguments.is<JsonObjectConst>()) return CommandError::INVALID_PARAMS;
  JsonObjectConst object = arguments.as<JsonObjectConst>();
  if (command.operation == Operation::STATUS) {
    return object.size() ? CommandError::INVALID_PARAMS : CommandError::NONE;
  }
  if (command.operation == Operation::ORB) {
    bool valid = object.size() == 2 && only_keys(object, "color", "radius") &&
                 orb_values(plain(object["color"]), object["radius"], command);
    return valid ? CommandError::NONE : CommandError::INVALID_PARAMS;
  }
  bool valid = object.size() == 1 && only_keys(object, "text", nullptr) &&
               screen_text(object["text"], command.text);
  return valid ? CommandError::NONE : CommandError::INVALID_PARAMS;
}

CommandError apply(const Command& command) {
  if (command.operation == Operation::ORB &&
      !display_set_orb(command.color, command.radius)) {
    return CommandError::INVALID_PARAMS;
  }
  if (command.operation == Operation::TEXT) display_set_text(command.text);
  return CommandError::NONE;
}

void respond(JsonDocument& receipt, const char* id, const Command* command, CommandError error) {
  receipt.clear();
  receipt["type"] = "receipt";
  receipt["request_id"] = id;
  if (error != CommandError::NONE) {
    receipt["ok"] = false;
    receipt["error"]["code"] = command_error_code(error);
    return;
  }
  DisplayConfig config;
  display_snapshot(config);
  char hex[8];
  snprintf(hex, sizeof(hex), "#%06lx", static_cast<unsigned long>(config.color));
  receipt["ok"] = true;
  receipt["operation"] = OPERATION_NAMES[static_cast<unsigned>(command->operation)];
  receipt["revision"] = config.revision;
  receipt["state"] = unsigned(slate_get_state());
  receipt["color"] = hex;
  receipt["radius"] = config.radius;
  receipt["text"] = config.text;
  receipt["custom"] = config.custom;
}

CommandError run(JsonDocument& receipt, const char* id, const char* operation,
                 JsonVariantConst arguments) {
  Command command = {};
  CommandError error = CommandError::NONE;
  if (!lower_hex(id, 32)) error = CommandError::INVALID_PARAMS;
  else if (!operation || !find_operation(operation, command.operation)) error = CommandError::UNSUPPORTED;
  else error = parse_arguments(arguments, command);
  if (error == CommandError::NONE) error = apply(command);
  respond(receipt, lower_hex(id, 32) ? id : "", &command, error);
  return error;
}

void log_rejection(const char* id, CommandError error) {
  console_printf("slate.device.rejected: %s %s\n", id, command_error_code(error));
}
}

const char* command_error_code(CommandError error) {
  switch (error) {
    case CommandError::TURN_EXPIRED: return "turn_expired";
    case CommandError::INVALID_PARAMS: return "invalid_params";
    case CommandError::UNSUPPORTED: return "unsupported";
    default: return "";
  }
}

CommandError device_cloud_command(JsonDocument& receipt, JsonVariantConst message,
                                  const char* active_turn) {
  const char* request = plain(message["request_id"]);
  const char* id = request && lower_hex(request, 32) ? request : "";
  const char* turn = plain(message["turn_id"]);
  bool current = active_turn && active_turn[0] && turn && !strcmp(turn, active_turn);
  CommandError error = CommandError::TURN_EXPIRED;
  if (current) {
    error = run(receipt, request ? request : "", plain(message["operation"]),
                message["arguments"]);
  } else {
    respond(receipt, id, nullptr, error);
  }
  if (error != CommandError::NONE) log_rejection(id, error);
  return error;
}

void device_serial_command(char* line) {
  char id[34] = {}, word[8] = {}, argument[129] = {}, extra[2] = {};
  int consumed = 0;
  int fields = sscanf(line, "%33s %7s %128[^\n]%n", id, word, argument, &consumed);
  if (!lower_hex(id, 32)) {
    console_line("slate.device.error: invalid request id");
    return;
  }
  JsonDocument arguments, receipt;
  arguments.to<JsonObject>();
  const char* operation = "unsupported";
  bool malformed = fields < 2 || (fields == 3 && line[consumed]);
  if (!strcmp(word, "status")) {
    operation = "get_status";
    malformed |= fields != 2;
  } else if (!strcmp(word, "orb")) {
    operation = "set_orb";
    char hex[7] = {};
    float radius = 0;
    if (fields == 3 && sscanf(argument, "%6s %f %1s", hex, &radius, extra) == 2 &&
        strlen(hex) == 6) {
      char color[8];
      snprintf(color, sizeof(color), "#%s", hex);
      arguments["color"] = color;
      arguments["radius"] = radius;
    } else {
      malformed = true;
    }
  } else if (!strcmp(word, "text")) {
    operation = "show_text";
    size_t length = strlen(argument);
    char text[SCREEN_TEXT_MAX + 1] = {};
    bool valid = length <= 2 * SCREEN_TEXT_MAX && length % 2 == 0;
    for (size_t i = 0; valid && i < length; i += 2) {
      valid = hex_digit(argument[i]) && hex_digit(argument[i + 1]);
      char pair[] = {argument[i], argument[i + 1], 0};
      unsigned value = valid ? strtoul(pair, nullptr, 16) : 0;
      valid = valid && value >= 32 && value <= 126;
      text[i / 2] = char(value);
    }
    if (valid) arguments["text"] = text;
    else malformed = true;
  }
  CommandError error;
  if (malformed && strcmp(operation, "unsupported")) {
    error = CommandError::INVALID_PARAMS;
    respond(receipt, id, nullptr, error);
  } else {
    error = run(receipt, id, operation, arguments.as<JsonVariantConst>());
  }
  if (error == CommandError::NONE && !strcmp(operation, "get_status")) cloud_health(receipt);
  if (error != CommandError::NONE) log_rejection(id, error);
  device_print_receipt(receipt);
}

void device_print_receipt(const JsonDocument& sent) {
  JsonDocument receipt = sent;
  if (receipt["ok"] == true) {
    const char* text = receipt["text"] | "";
    char hex[2 * SCREEN_TEXT_MAX + 1] = {};
    for (unsigned i = 0; text[i] && i < SCREEN_TEXT_MAX; ++i) {
      snprintf(hex + 2 * i, 3, "%02x", unsigned(uint8_t(text[i])));
    }
    receipt["text_hex"] = hex;
    receipt.remove("text");
  }
  receipt.remove("type");
  char head[96];
  int prefix = snprintf(head, sizeof(head), "slate.device:%s ", receipt["request_id"] | "");
  if (prefix < 0 || size_t(prefix) >= sizeof(head)) prefix = 0;
  size_t body = measureJson(receipt);
  char* line = static_cast<char*>(malloc(prefix + body + 3));
  if (!line) {
    console_line("slate.device.error: no memory for the receipt");
    return;
  }
  memcpy(line, head, prefix);
  serializeJson(receipt, line + prefix, body + 1);
  memcpy(line + prefix + body, "\r\n", 2);
  console_write(line, prefix + body + 2);
  free(line);
}

namespace {
struct Replacement {
  uint32_t code;
  const char* ascii;
};

constexpr Replacement REPLACEMENTS[] = {
    {0x00a0, " "},  {0x2010, "-"},  {0x2011, "-"},  {0x2012, "-"},   {0x2013, "-"},
    {0x2014, "-"},  {0x2018, "'"},  {0x2019, "'"},  {0x201c, "\""}, {0x201d, "\""},
    {0x2026, "..."}, {0x2022, "-"},
};

size_t decode(const char* text, uint32_t& code) {
  uint8_t lead = uint8_t(text[0]);
  size_t length = lead < 0x80 ? 1 : (lead & 0xe0) == 0xc0 ? 2 : (lead & 0xf0) == 0xe0 ? 3
                  : (lead & 0xf8) == 0xf0 ? 4 : 0;
  if (!length) {
    code = 0xfffd;
    return 1;
  }
  code = length == 1 ? lead : lead & (0x7f >> length);
  for (size_t i = 1; i < length; ++i) {
    uint8_t next = uint8_t(text[i]);
    if ((next & 0xc0) != 0x80) {
      code = 0xfffd;
      return i;
    }
    code = (code << 6) | (next & 0x3f);
  }
  return length;
}

void append(char* out, size_t& used, size_t limit, const char* piece) {
  for (; *piece && used < limit; ++piece) {
    if (*piece == ' ' && (!used || out[used - 1] == ' ')) continue;
    out[used++] = *piece;
  }
}
}

size_t device_screen_detail(const char* text, char* out, size_t size) {
  if (!size) return 0;
  constexpr size_t WORKING = 4 * SCREEN_TEXT_MAX;
  char clean[WORKING + 1];
  size_t used = 0;
  for (const char* cursor = text ? text : ""; *cursor && used < WORKING;) {
    uint32_t code;
    cursor += decode(cursor, code);
    if (code >= 32 && code <= 126) {
      char single[] = {char(code), 0};
      append(clean, used, WORKING, single);
    } else if (code == '\n' || code == '\r' || code == '\t') {
      append(clean, used, WORKING, " ");
    } else {
      for (const Replacement& replacement : REPLACEMENTS) {
        if (replacement.code == code) append(clean, used, WORKING, replacement.ascii);
      }
    }
  }
  while (used && clean[used - 1] == ' ') --used;
  clean[used] = 0;
  size_t limit = std::min(size - 1, SCREEN_TEXT_MAX);
  size_t length = used;
  if (length > limit && limit < 4) {
    length = limit;
  } else if (length > limit) {
    size_t sentence = 0;
    for (size_t i = 1; i < used && i <= limit; ++i) {
      if ((clean[i - 1] == '.' || clean[i - 1] == '!' || clean[i - 1] == '?') &&
          clean[i] == ' ') {
        sentence = i;
      }
    }
    if (sentence >= limit / 2) {
      length = sentence;
    } else {
      size_t cut = limit - 3;
      while (cut && clean[cut] != ' ') --cut;
      if (!cut) cut = limit - 3;
      while (cut && clean[cut - 1] == ' ') --cut;
      memcpy(out, clean, cut);
      memcpy(out + cut, "...", 3);
      out[cut + 3] = 0;
      return cut + 3;
    }
  }
  while (length && clean[length - 1] == ' ') --length;
  memcpy(out, clean, length);
  out[length] = 0;
  return length;
}
