#include "console.h"
#include "wifi_login.h"
#include <string.h>

char* provision_field(char*& cursor, bool& unclosed) {
  unclosed = false;
  while (*cursor == ' ') ++cursor;
  if (!*cursor) return nullptr;
  char quote = *cursor == '\"' || *cursor == '\'' ? *cursor++ : 0;
  char* field = cursor;
  if (quote) {
    char* end = strchr(cursor, quote);
    if (!end) {
      cursor += strlen(cursor);
      unclosed = true;
      return nullptr;
    }
    cursor = end;
  } else {
    cursor = strchr(cursor, ' ');
    if (!cursor) {
      cursor = field + strlen(field);
      return field;
    }
  }
  *cursor++ = 0;
  return field;
}

static bool printable(const char* value) {
  for (const unsigned char* byte = reinterpret_cast<const unsigned char*>(value); *byte; ++byte) {
    if (*byte < 0x20 || *byte == 0x7f) return false;
  }
  return true;
}

const char* check_wifi_fields(const WifiFields& fields) {
  if (!fields.ssid || !*fields.ssid) return "missing network name";
  if (strlen(fields.ssid) > WIFI_SSID_MAX) return "network name over 32 bytes";
  if (!fields.password) return "missing password";
  if (!fields.identity) {
    if (strlen(fields.password) > WIFI_PASSWORD_MAX) return "password over 64 bytes";
    return nullptr;
  }
  const char* anonymous = fields.anonymous ? fields.anonymous : "";
  const char* domain = fields.domain ? fields.domain : "";
  if (!*fields.identity) return "identity empty";
  if (strlen(fields.identity) > WIFI_IDENTITY_MAX) return "identity over 127 bytes";
  if (!printable(fields.identity)) return "identity has a control character";
  if (!*fields.password) return "enterprise password empty";
  if (strlen(fields.password) > WIFI_EAP_PASSWORD_MAX) return "enterprise password over 127 bytes";
  if (!printable(fields.password)) return "enterprise password has a control character";
  if (strlen(anonymous) > WIFI_IDENTITY_MAX) return "anonymous identity over 127 bytes";
  if (!printable(anonymous)) return "anonymous identity has a control character";
  if (strlen(domain) > WIFI_DOMAIN_MAX) return "server domain over 253 bytes";
  for (const char* c = domain; *c; ++c) {
    if (*c <= ' ' || *c >= 0x7f) return "server domain must be printable ASCII";
  }
  return nullptr;
}

const char* parse_wifi_fields(char* arguments, WifiFields& fields) {
  fields = {};
  char* cursor = arguments;
  bool unclosed = false;
  char* values[6] = {};
  int count = 0;
  while (count < 6) {
    values[count] = provision_field(cursor, unclosed);
    if (unclosed) return "unclosed quote";
    if (!values[count]) break;
    ++count;
  }
  if (count > 5) return "too many fields";
  fields.ssid = count > 0 ? values[0] : nullptr;
  fields.password = count > 1 ? values[1] : nullptr;
  if (count > 2) {
    fields.identity = values[2];
    fields.anonymous = count > 3 ? values[3] : "";
    fields.domain = count > 4 ? values[4] : "";
  }
  const char* problem = check_wifi_fields(fields);
  if (problem) fields = {};
  return problem;
}

const char* check_ca_line(const char* line, size_t staged) {
  size_t length = strlen(line);
  if (!length) return "empty line";
  if (length > WIFI_CA_LINE_MAX) return "line over 76 bytes";
  for (const char* c = line; *c; ++c) {
    if (*c < ' ' || *c >= 0x7f) return "line must be printable ASCII";
  }
  if (staged + length + 1 > WIFI_CA_MAX) return "certificate over 3000 bytes";
  return nullptr;
}

static constexpr unsigned char WIFI_RECORD_VERSION = 1;
static constexpr size_t WIFI_RECORD_LIMITS[WIFI_RECORD_FIELDS] = {
    WIFI_SSID_MAX, WIFI_EAP_PASSWORD_MAX, WIFI_IDENTITY_MAX,
    WIFI_IDENTITY_MAX, WIFI_DOMAIN_MAX, WIFI_CA_KEY_SIZE - 1};

size_t encode_wifi_record(const WifiRecord& record, unsigned char* out, size_t capacity) {
  if (!capacity) return 0;
  size_t size = 0;
  out[size++] = WIFI_RECORD_VERSION;
  for (int i = 0; i < WIFI_RECORD_FIELDS; ++i) {
    const char* value = record.field[i] ? record.field[i] : "";
    size_t length = strlen(value);
    if (length > WIFI_RECORD_LIMITS[i] || size + length + 1 > capacity) return 0;
    memcpy(out + size, value, length + 1);
    size += length + 1;
  }
  return size;
}

const char* decode_wifi_record(unsigned char* data, size_t size, WifiRecord& record) {
  record = {};
  if (!size || data[0] != WIFI_RECORD_VERSION) return "unknown record version";
  size_t offset = 1;
  for (int i = 0; i < WIFI_RECORD_FIELDS; ++i) {
    const void* end = memchr(data + offset, 0, size - offset);
    if (!end) return "record cut short";
    size_t length = static_cast<const unsigned char*>(end) - (data + offset);
    if (length > WIFI_RECORD_LIMITS[i]) return "record field too long";
    record.field[i] = reinterpret_cast<const char*>(data + offset);
    offset += length + 1;
  }
  if (offset != size) return "record has trailing bytes";
  if (!*record.field[0]) return "record has no network name";
  if (*record.field[5] && !is_wifi_ca_key(record.field[5])) return "record has a bad CA key";
  return nullptr;
}

void wifi_ca_key(const char* pem, size_t length, char key[WIFI_CA_KEY_SIZE]) {
  unsigned long hash = 2166136261UL;
  for (size_t i = 0; i < length; ++i) {
    hash ^= static_cast<unsigned char>(pem[i]);
    hash = (hash * 16777619UL) & 0xffffffffUL;
  }
  static const char digits[] = "0123456789abcdef";
  key[0] = 'c';
  key[1] = 'a';
  for (int i = 0; i < 8; ++i) key[2 + i] = digits[(hash >> (28 - 4 * i)) & 0xf];
  key[10] = 0;
}

bool is_wifi_ca_key(const char* key) {
  if (strlen(key) != WIFI_CA_KEY_SIZE - 1 || key[0] != 'c' || key[1] != 'a') return false;
  for (const char* c = key + 2; *c; ++c) {
    if (!((*c >= '0' && *c <= '9') || (*c >= 'a' && *c <= 'f'))) return false;
  }
  return true;
}

WifiRetry wifi_retry(const WifiRetryInput& input) {
  if (input.since_begin >= input.restart_wait) return WifiRetry::restart;
  if (input.since_event < input.quiet_wait) return WifiRetry::wait;
  return input.driver_matches ? WifiRetry::reconnect : WifiRetry::restart;
}
