#pragma once
#include <stddef.h>
#include <stdint.h>
#include <ArduinoJson.h>

enum class CommandError : uint8_t { NONE, TURN_EXPIRED, INVALID_PARAMS, UNSUPPORTED };

constexpr size_t SCREEN_TEXT_MAX = 64;

const char* command_error_code(CommandError error);
CommandError device_cloud_command(JsonDocument& receipt, JsonVariantConst message,
                                  const char* active_turn);
void device_serial_command(char* line);
void device_print_receipt(const JsonDocument& receipt);
size_t device_screen_detail(const char* text, char* out, size_t size);
