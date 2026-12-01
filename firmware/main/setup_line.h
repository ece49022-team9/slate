#pragma once
#include <stddef.h>
#include <stdint.h>
#include "wifi_login.h"

constexpr size_t SETUP_LINE_MAX = 767;
constexpr int SETUP_SCAN_MAX = 12;
constexpr int SETUP_WEAK_RSSI = -75;
constexpr size_t SETUP_TOKEN_BYTES = 32;
constexpr size_t SETUP_TOKEN_TEXT = 43;
constexpr size_t SETUP_URL_MAX = 300;
constexpr size_t SETUP_NAME_TEXT = 44;

size_t setup_b64_encode(const uint8_t* data, size_t size, char* out, size_t capacity);
bool setup_b64_decode(const char* text, size_t length, uint8_t* out, size_t capacity,
                      size_t& size);

enum class SetupSecurity : uint8_t { OPEN, WEP, WPA, WPA2, WPA3, WPA2_WPA3, ENTERPRISE, OTHER };
const char* setup_security_name(SetupSecurity security);

struct SetupNetwork {
  uint8_t ssid[WIFI_SSID_MAX];
  uint8_t ssid_length;
  int8_t rssi;
  uint8_t channel;
  SetupSecurity security;
};

int setup_select_networks(SetupNetwork* networks, int count);
size_t setup_format_network(const SetupNetwork& network, char* out, size_t capacity);

struct SetupJoin {
  char ssid[WIFI_SSID_MAX + 1];
  char password[WIFI_EAP_PASSWORD_MAX + 1];
  char identity[WIFI_IDENTITY_MAX + 1];
  char anonymous[WIFI_IDENTITY_MAX + 1];
  char domain[WIFI_DOMAIN_MAX + 1];
  WifiFields fields;
};

const char* setup_parse_join(const char* arguments, SetupJoin& join);
const char* setup_parse_name(const char* text, char name[WIFI_SSID_MAX + 1]);

enum class JoinFailure : uint8_t {
  NONE,
  WRONG_PASSWORD,
  NOT_FOUND,
  REJECTED,
  WEAK_SIGNAL,
  NO_ADDRESS,
  TIMEOUT
};

struct JoinWatch {
  bool seen;
  int8_t rssi;
  bool associated;
  uint8_t handshake_failures;
  uint8_t missing;
};

void join_watch_start(JoinWatch& watch, bool seen, int rssi);
JoinFailure join_watch_disconnect(JoinWatch& watch, unsigned reason);
JoinFailure join_watch_deadline(const JoinWatch& watch);
const char* join_failure_name(JoinFailure failure);
const char* join_failure_text(JoinFailure failure);

size_t setup_format_hello(char* out, size_t capacity, const char* name, const uint8_t mac[6],
                          bool linked, bool up, const char* ssid);
const char* setup_link_url(const char* origin, bool allow_http, char* url, size_t capacity);
void setup_hardware_id(const uint8_t mac[6], char out[13]);
void setup_display_name(const char* ssid, char* out, size_t capacity);

struct SetupLineBuffer {
  char data[SETUP_LINE_MAX + 1];
  size_t size;
  bool overflow;
};

enum class SetupLineResult : uint8_t { PARTIAL, LINE, TOO_LONG, INVALID };
SetupLineResult setup_line_take(SetupLineBuffer& buffer, const uint8_t*& bytes, size_t& count);
bool setup_line_valid(const char* line, size_t length);
void setup_line_clear(SetupLineBuffer& buffer);
