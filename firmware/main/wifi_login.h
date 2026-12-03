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
const char* check_wifi_fields(const WifiFields& fields);
const char* parse_wifi_fields(char* arguments, WifiFields& fields);
const char* check_ca_line(const char* line, size_t staged);

constexpr int WIFI_RECORD_FIELDS = 6;
constexpr size_t WIFI_CA_KEY_SIZE = 11;
constexpr size_t WIFI_RECORD_MAX = 1 + WIFI_RECORD_FIELDS + WIFI_SSID_MAX + WIFI_EAP_PASSWORD_MAX +
                                   2 * WIFI_IDENTITY_MAX + WIFI_DOMAIN_MAX + WIFI_CA_KEY_SIZE - 1;

struct WifiRecord {
  const char* field[WIFI_RECORD_FIELDS];
};

size_t encode_wifi_record(const WifiRecord& record, unsigned char* out, size_t capacity);
const char* decode_wifi_record(unsigned char* data, size_t size, WifiRecord& record);
void wifi_ca_key(const char* pem, size_t length, char key[WIFI_CA_KEY_SIZE]);
bool is_wifi_ca_key(const char* key);

enum class WifiRetry { wait, reconnect, restart };

struct WifiRetryInput {
  unsigned long since_event;
  unsigned long since_begin;
  unsigned long quiet_wait;
  unsigned long restart_wait;
  bool driver_matches;
};

WifiRetry wifi_retry(const WifiRetryInput& input);
