#pragma once
#include <stddef.h>

constexpr size_t WIFI_SSID_MAX = 32;
constexpr size_t WIFI_PASSWORD_MAX = 64;
constexpr size_t WIFI_EAP_PASSWORD_MAX = 127;
constexpr size_t WIFI_IDENTITY_MAX = 127;
constexpr size_t WIFI_DOMAIN_MAX = 253;
constexpr size_t WIFI_CA_MAX = 3000;
constexpr size_t WIFI_CA_LINE_MAX = 76;

struct WifiFields {
  const char* ssid;
  const char* password;
  const char* identity;
  const char* anonymous;
  const char* domain;
};

char* provision_field(char*& cursor, bool& unclosed);
const char* parse_wifi_fields(char* arguments, WifiFields& fields);
const char* check_ca_line(const char* line, size_t staged);
