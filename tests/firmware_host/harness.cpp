#include <cstdarg>
#include <cstdio>
#include <ArduinoJson.h>
#include <cstring>
#include <iostream>
#include <string>
#include "Arduino.h"
#include "cloud.h"
#include "console.h"
#include "device_command.h"
#include "display.h"
#include "slate_state.h"

HostSerial Serial;

void console_write(const void* data, size_t size) {
  Serial.printed.append(static_cast<const char*>(data), size);
}
void console_printf(const char* format, ...) {
  char buffer[1024];
  va_list arguments;
  va_start(arguments, format);
  std::vsnprintf(buffer, sizeof(buffer), format, arguments);
  va_end(arguments);
  Serial.printed += buffer;
}
void console_line(const char* text) {
  Serial.printed += text;
  Serial.printed += "\n";
}

static constexpr DisplayConfig RESTING{false, 0xffffff, 27.0f, "", 0, LinkStatus::ONLINE,
                                       TurnOutcome::NONE, false, false};
static DisplayConfig shown = RESTING;

bool display_set_orb(uint32_t color, float radius) {
  if (color > 0xffffff || !(radius >= 10 && radius <= 45)) return false;
  shown.custom = true;
  shown.color = color;
  shown.radius = radius;
  ++shown.revision;
  return true;
}

void display_set_text(const char* text) {
  std::strncpy(shown.text, text, sizeof(shown.text) - 1);
  shown.text[sizeof(shown.text) - 1] = 0;
  ++shown.revision;
}

void display_snapshot(DisplayConfig& config) { config = shown; }

SlateState slate_get_state() { return SLATE_RESPOND; }

void cloud_health(JsonDocument& receipt) {
  receipt["network"] = true;
  receipt["cloud"] = true;
  receipt["rssi"] = -50;
}

static void answer_cloud(JsonDocument& request, JsonDocument& answer) {
  JsonDocument message;
  DeserializationError error = deserializeJson(message, request["raw"].as<const char*>());
  if (error) {
    answer["parse_error"] = error.c_str();
    return;
  }
  JsonDocument receipt;
  CommandError result =
      device_cloud_command(receipt, message.as<JsonVariantConst>(), request["active_turn"] | "");
  answer["receipt"] = receipt;
  answer["code"] = command_error_code(result);
}

static void answer_serial(JsonDocument& request) {
  std::string line = request["line"] | "";
  std::string buffer = line;
  device_serial_command(buffer.data());
}

int main() {
  std::string line;
  while (std::getline(std::cin, line)) {
    JsonDocument request, answer;
    DeserializationError parsed = deserializeJson(request, line);
    if (parsed) {
      answer["harness_error"] = parsed.c_str();
    } else {
      shown = RESTING;
      Serial.printed.clear();
      const char* kind = request["kind"] | "";
      if (!std::strcmp(kind, "cloud")) {
        answer_cloud(request, answer);
      } else if (!std::strcmp(kind, "serial")) {
        answer_serial(request);
      } else if (!std::strcmp(kind, "detail")) {
        char detail[SCREEN_TEXT_MAX + 1] = {};
        device_screen_detail(request["text"] | "", detail, sizeof(detail));
        answer["detail"] = detail;
      } else {
        answer["harness_error"] = "unknown kind";
      }
      char hex[8];
      std::snprintf(hex, sizeof(hex), "#%06lx", static_cast<unsigned long>(shown.color));
      answer["printed"] = Serial.printed;
      answer["display"]["changed"] = shown.revision != 0;
      answer["display"]["color"] = hex;
      answer["display"]["radius"] = shown.radius;
      answer["display"]["text"] = shown.text;
    }
    serializeJson(answer, std::cout);
    std::cout << "\n" << std::flush;
  }
  return 0;
}
