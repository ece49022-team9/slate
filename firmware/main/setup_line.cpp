#include "setup_line.h"
#include <stdio.h>
#include <string.h>

static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

size_t setup_b64_encode(const uint8_t* data, size_t size, char* out, size_t capacity) {
  size_t length = size / 3 * 4 + (size % 3 ? size % 3 + 1 : 0);
  if (length + 1 > capacity) {
    if (capacity) out[0] = 0;
    return 0;
  }
  size_t at = 0;
  for (size_t i = 0; i < size; i += 3) {
    uint32_t chunk = uint32_t(data[i]) << 16;
    if (i + 1 < size) chunk |= uint32_t(data[i + 1]) << 8;
    if (i + 2 < size) chunk |= data[i + 2];
    size_t take = size - i >= 3 ? 4 : size - i + 1;
    for (size_t j = 0; j < take; ++j) out[at++] = B64[(chunk >> (18 - 6 * j)) & 0x3f];
  }
  out[at] = 0;
  return at;
}

static int b64_value(char c) {
  if (c >= 'A' && c <= 'Z') return c - 'A';
  if (c >= 'a' && c <= 'z') return c - 'a' + 26;
  if (c >= '0' && c <= '9') return c - '0' + 52;
  if (c == '-') return 62;
  if (c == '_') return 63;
  return -1;
}

bool setup_b64_decode(const char* text, size_t length, uint8_t* out, size_t capacity,
                      size_t& size) {
  size = 0;
  if (length % 4 == 1) return false;
  size_t decoded = length / 4 * 3 + (length % 4 ? length % 4 - 1 : 0);
  if (decoded > capacity) return false;
  uint32_t bits = 0;
  int count = 0;
  for (size_t i = 0; i < length; ++i) {
    int value = b64_value(text[i]);
    if (value < 0) return false;
    bits = (bits << 6) | uint32_t(value);
    count += 6;
    if (count >= 8) {
      count -= 8;
      out[size++] = uint8_t(bits >> count);
      bits &= (1u << count) - 1;
    }
  }
  if (bits) {
    size = 0;
    return false;
  }
  return true;
}

const char* setup_security_name(SetupSecurity security) {
  switch (security) {
    case SetupSecurity::OPEN: return "open";
    case SetupSecurity::WEP: return "wep";
    case SetupSecurity::WPA: return "wpa";
    case SetupSecurity::WPA2: return "wpa2";
    case SetupSecurity::WPA3: return "wpa3";
    case SetupSecurity::WPA2_WPA3: return "wpa2-wpa3";
    case SetupSecurity::ENTERPRISE: return "enterprise";
    default: return "other";
  }
}

static bool hidden(const SetupNetwork& network) {
  for (uint8_t i = 0; i < network.ssid_length; ++i) {
    if (network.ssid[i]) return false;
  }
  return true;
}

static int compare_names(const SetupNetwork& a, const SetupNetwork& b) {
  size_t shorter = a.ssid_length < b.ssid_length ? a.ssid_length : b.ssid_length;
  int order = memcmp(a.ssid, b.ssid, shorter);
  if (order) return order;
  return int(a.ssid_length) - int(b.ssid_length);
}

static bool before(const SetupNetwork& a, const SetupNetwork& b) {
  if (a.rssi != b.rssi) return a.rssi > b.rssi;
  int order = compare_names(a, b);
  if (order) return order < 0;
  if (a.security != b.security) return a.security < b.security;
  return a.channel < b.channel;
}

int setup_select_networks(SetupNetwork* networks, int count) {
  int kept = 0;
  for (int i = 0; i < count; ++i) {
    SetupNetwork network = networks[i];
    if (network.ssid_length > WIFI_SSID_MAX || hidden(network)) continue;
    int same = -1;
    for (int j = 0; j < kept && same < 0; ++j) {
      if (networks[j].security == network.security && !compare_names(networks[j], network)) same = j;
    }
    if (same < 0) networks[kept++] = network;
    else if (before(network, networks[same])) networks[same] = network;
  }
  for (int i = 1; i < kept; ++i) {
    SetupNetwork network = networks[i];
    int j = i;
    while (j > 0 && before(network, networks[j - 1])) {
      networks[j] = networks[j - 1];
      --j;
    }
    networks[j] = network;
  }
  return kept < SETUP_SCAN_MAX ? kept : SETUP_SCAN_MAX;
}

size_t setup_format_network(const SetupNetwork& network, char* out, size_t capacity) {
  char name[SETUP_NAME_TEXT + 1];
  setup_b64_encode(network.ssid, network.ssid_length, name, sizeof(name));
  int length = snprintf(out, capacity, "net %d %s %u %s", int(network.rssi),
                        setup_security_name(network.security), unsigned(network.channel), name);
  return length > 0 && size_t(length) < capacity ? size_t(length) : 0;
}

static const char* decode_field(const char* text, size_t length, char* out, size_t limit,
                                const char* too_long, const char* not_b64, const char* zero) {
  if (length / 4 * 3 + (length % 4 > 1 ? length % 4 - 1 : 0) > limit) return too_long;
  size_t size = 0;
  if (!setup_b64_decode(text, length, reinterpret_cast<uint8_t*>(out), limit, size)) return not_b64;
  if (memchr(out, 0, size)) return zero;
  out[size] = 0;
  return nullptr;
}

const char* setup_parse_join(const char* arguments, SetupJoin& join) {
  memset(&join, 0, sizeof(join));
  const char* start[6] = {};
  size_t length[6] = {};
  int count = 0;
  const char* cursor = arguments;
  while (count < 6) {
    const char* space = strchr(cursor, ' ');
    start[count] = cursor;
    length[count] = space ? size_t(space - cursor) : strlen(cursor);
    ++count;
    if (!space) break;
    cursor = space + 1;
  }
  if (count > 5) return "too many fields";
  bool enterprise = count > 2;
  const char* problem =
      decode_field(start[0], length[0], join.ssid, WIFI_SSID_MAX, "network name over 32 bytes",
                   "network name is not base64url", "network name has a zero byte");
  if (!problem && count > 1) {
    problem = decode_field(start[1], length[1], join.password, WIFI_EAP_PASSWORD_MAX,
                           enterprise ? "enterprise password over 127 bytes"
                                      : "password over 64 bytes",
                           "password is not base64url", "password has a zero byte");
  }
  if (!problem && count > 2) {
    problem = decode_field(start[2], length[2], join.identity, WIFI_IDENTITY_MAX,
                           "identity over 127 bytes", "identity is not base64url",
                           "identity has a control character");
  }
  if (!problem && count > 3) {
    problem = decode_field(start[3], length[3], join.anonymous, WIFI_IDENTITY_MAX,
                           "anonymous identity over 127 bytes",
                           "anonymous identity is not base64url",
                           "anonymous identity has a control character");
  }
  if (!problem && count > 4) {
    problem = decode_field(start[4], length[4], join.domain, WIFI_DOMAIN_MAX,
                           "server domain over 253 bytes", "server domain is not base64url",
                           "server domain must be printable ASCII");
  }
  if (!problem) {
    join.fields.ssid = join.ssid;
    join.fields.password = count > 1 ? join.password : nullptr;
    if (enterprise) {
      join.fields.identity = join.identity;
      join.fields.anonymous = join.anonymous;
      join.fields.domain = join.domain;
    }
    problem = check_wifi_fields(join.fields);
  }
  if (problem) memset(&join, 0, sizeof(join));
  return problem;
}

const char* setup_parse_name(const char* text, char name[WIFI_SSID_MAX + 1]) {
  memset(name, 0, WIFI_SSID_MAX + 1);
  const char* problem =
      decode_field(text, strlen(text), name, WIFI_SSID_MAX, "network name over 32 bytes",
                   "network name is not base64url", "network name has a zero byte");
  if (!problem && !*name) problem = "missing network name";
  return problem;
}

static bool handshake_failure(unsigned reason) {
  return reason == 2 || reason == 15 || reason == 202 || reason == 204;
}

static bool missing_network(unsigned reason) {
  return reason == 201 || reason == 210 || reason == 211;
}

void join_watch_start(JoinWatch& watch, bool seen, int rssi) {
  watch = {};
  watch.seen = seen;
  watch.rssi = int8_t(rssi < -128 ? -128 : rssi > 127 ? 127 : rssi);
}

static bool weak(const JoinWatch& watch) { return watch.seen && watch.rssi < SETUP_WEAK_RSSI; }

JoinFailure join_watch_disconnect(JoinWatch& watch, unsigned reason) {
  watch.associated = false;
  if (reason == 23) return JoinFailure::REJECTED;
  if (handshake_failure(reason)) {
    if (watch.handshake_failures < 255) ++watch.handshake_failures;
    if (watch.handshake_failures >= 2 && watch.seen) {
      return weak(watch) ? JoinFailure::WEAK_SIGNAL : JoinFailure::WRONG_PASSWORD;
    }
    return JoinFailure::NONE;
  }
  if (missing_network(reason)) {
    if (watch.missing < 255) ++watch.missing;
    if (watch.missing >= (watch.seen ? 2 : 1)) {
      return weak(watch) ? JoinFailure::WEAK_SIGNAL : JoinFailure::NOT_FOUND;
    }
  }
  return JoinFailure::NONE;
}

JoinFailure join_watch_deadline(const JoinWatch& watch) {
  if (watch.associated) return JoinFailure::NO_ADDRESS;
  if (weak(watch)) return JoinFailure::WEAK_SIGNAL;
  if (watch.handshake_failures) return JoinFailure::WRONG_PASSWORD;
  if (watch.missing) return JoinFailure::NOT_FOUND;
  return JoinFailure::TIMEOUT;
}

const char* join_failure_name(JoinFailure failure) {
  switch (failure) {
    case JoinFailure::WRONG_PASSWORD: return "wrong_password";
    case JoinFailure::NOT_FOUND: return "not_found";
    case JoinFailure::REJECTED: return "rejected";
    case JoinFailure::WEAK_SIGNAL: return "weak_signal";
    case JoinFailure::NO_ADDRESS: return "no_address";
    case JoinFailure::TIMEOUT: return "timeout";
    default: return "none";
  }
}

const char* join_failure_text(JoinFailure failure) {
  switch (failure) {
    case JoinFailure::WRONG_PASSWORD: return "Wrong Wi-Fi password";
    case JoinFailure::NOT_FOUND: return "Network not found";
    case JoinFailure::REJECTED: return "Wi-Fi sign-in rejected";
    case JoinFailure::WEAK_SIGNAL: return "Wi-Fi signal too weak";
    case JoinFailure::NO_ADDRESS: return "No address from Wi-Fi";
    case JoinFailure::TIMEOUT: return "Wi-Fi join timed out";
    default: return "";
  }
}

size_t setup_format_hello(char* out, size_t capacity, const char* name, const uint8_t mac[6],
                          bool linked, bool up, const char* ssid) {
  char encoded[SETUP_NAME_TEXT + 1] = {};
  size_t ssid_length = ssid ? strlen(ssid) : 0;
  if (ssid_length > WIFI_SSID_MAX) ssid_length = 0;
  setup_b64_encode(reinterpret_cast<const uint8_t*>(ssid ? ssid : ""), ssid_length, encoded,
                   sizeof(encoded));
  int length = snprintf(out, capacity,
                        "hello v=2 name=%s mac=%02x:%02x:%02x:%02x:%02x:%02x linked=%d net=%s ssid=%s",
                        name, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5], linked ? 1 : 0,
                        up ? "up" : "down", encoded);
  return length > 0 && size_t(length) < capacity ? size_t(length) : 0;
}

const char* setup_link_url(const char* origin, bool allow_http, char* url, size_t capacity) {
  if (capacity) url[0] = 0;
  bool secure = !strncmp(origin, "https://", 8);
  if (!secure && !(allow_http && !strncmp(origin, "http://", 7))) {
    return allow_http ? "origin must be http or https" : "origin must be https";
  }
  const char* host = origin + (secure ? 8 : 7);
  size_t host_length = 0;
  while (host[host_length] && host[host_length] != ':' && host[host_length] != '/') {
    char c = host[host_length];
    bool allowed = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                   c == '.' || c == '-';
    if (!allowed) return "origin host is invalid";
    ++host_length;
  }
  if (!host_length || host_length > 253 || host[0] == '.' || host[0] == '-' ||
      host[host_length - 1] == '.' || host[host_length - 1] == '-') {
    return "origin host is invalid";
  }
  const char* rest = host + host_length;
  unsigned long port = 0;
  if (*rest == ':') {
    ++rest;
    int digits = 0;
    while (*rest >= '0' && *rest <= '9' && digits < 6) {
      port = port * 10 + unsigned(*rest++ - '0');
      ++digits;
    }
    if (!digits || port < 1 || port > 65535) return "origin port is invalid";
  }
  if (*rest) return "origin has a path";
  char host_lower[254];
  for (size_t i = 0; i < host_length; ++i) {
    char c = host[i];
    host_lower[i] = c >= 'A' && c <= 'Z' ? char(c - 'A' + 'a') : c;
  }
  host_lower[host_length] = 0;
  char port_text[8] = "";
  if (port) snprintf(port_text, sizeof(port_text), ":%lu", port);
  int length = snprintf(url, capacity, "%s://%s%s/api/device/socket", secure ? "wss" : "ws",
                        host_lower, port_text);
  if (length <= 0 || size_t(length) >= capacity) {
    if (capacity) url[0] = 0;
    return "origin too long";
  }
  return nullptr;
}

void setup_hardware_id(const uint8_t mac[6], char out[13]) {
  snprintf(out, 13, "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

static uint32_t next_code_point(const uint8_t*& at, const uint8_t* end) {
  uint8_t first = *at++;
  if (first < 0x80) return first;
  int extra = first >= 0xf0 && first <= 0xf4 ? 3 : first >= 0xe0 ? 2 : first >= 0xc2 && first < 0xe0 ? 1 : -1;
  if (extra < 0 || first > 0xf4) return 0xfffd;
  uint32_t code = first & (0x3f >> extra);
  for (int i = 0; i < extra; ++i) {
    if (at >= end || (*at & 0xc0) != 0x80) return 0xfffd;
    code = (code << 6) | (*at++ & 0x3f);
  }
  uint32_t minimum = extra == 3 ? 0x10000 : extra == 2 ? 0x800 : 0x80;
  if (code < minimum || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) return 0xfffd;
  return code;
}

void setup_display_name(const char* ssid, char* out, size_t capacity) {
  if (!capacity) return;
  const uint8_t* at = reinterpret_cast<const uint8_t*>(ssid);
  const uint8_t* end = at + strlen(ssid);
  size_t size = 0;
  while (at < end && size + 1 < capacity) {
    uint32_t code = next_code_point(at, end);
    char shown = code >= 32 && code <= 126 ? char(code)
                 : code == 0x2018 || code == 0x2019 || code == 0x201b || code == 0x2032 ? '\''
                 : code == 0x201c || code == 0x201d ? '"'
                 : code == 0x2013 || code == 0x2014 ? '-'
                 : code == 0x00a0 ? ' '
                                  : '?';
    out[size++] = shown;
  }
  out[size] = 0;
}

bool setup_line_valid(const char* line, size_t length) {
  unsigned remaining = 0, code = 0, minimum = 0;
  for (size_t i = 0; i < length; ++i) {
    uint8_t byte = uint8_t(line[i]);
    if (remaining) {
      if ((byte & 0xc0) != 0x80) return false;
      code = (code << 6) | (byte & 0x3f);
      if (!--remaining && (code < minimum || code > 0x10ffff ||
                           (code >= 0xd800 && code <= 0xdfff))) {
        return false;
      }
    } else if (byte < 0x80) {
      if (!byte || byte == '\n' || byte == '\r') return false;
    } else {
      remaining = byte >= 0xf0 && byte <= 0xf4   ? 3
                  : byte >= 0xe0 && byte <= 0xef ? 2
                  : byte >= 0xc2 && byte <= 0xdf ? 1
                                                 : 0;
      if (!remaining) return false;
      minimum = remaining == 3 ? 0x10000 : remaining == 2 ? 0x800 : 0x80;
      code = byte & (0x7f >> remaining);
    }
  }
  return !remaining;
}

void setup_line_clear(SetupLineBuffer& buffer) {
  memset(buffer.data, 0, sizeof(buffer.data));
  buffer.size = 0;
  buffer.overflow = false;
}

SetupLineResult setup_line_take(SetupLineBuffer& buffer, const uint8_t*& bytes, size_t& count) {
  while (count) {
    uint8_t byte = *bytes++;
    --count;
    if (byte != '\n') {
      if (buffer.size < SETUP_LINE_MAX) buffer.data[buffer.size++] = char(byte);
      else buffer.overflow = true;
      continue;
    }
    if (buffer.overflow) {
      setup_line_clear(buffer);
      return SetupLineResult::TOO_LONG;
    }
    if (buffer.size && buffer.data[buffer.size - 1] == '\r') --buffer.size;
    buffer.data[buffer.size] = 0;
    if (!buffer.size) continue;
    if (!setup_line_valid(buffer.data, buffer.size)) {
      setup_line_clear(buffer);
      return SetupLineResult::INVALID;
    }
    buffer.size = 0;
    return SetupLineResult::LINE;
  }
  return SetupLineResult::PARTIAL;
}
