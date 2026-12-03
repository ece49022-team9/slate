#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include "wifi_login.h"

static std::string unhex(const char* text) {
  std::string bytes;
  for (size_t i = 0; text[i] && text[i + 1]; i += 2) {
    char pair[3] = {text[i], text[i + 1], 0};
    bytes.push_back(static_cast<char>(strtoul(pair, nullptr, 16)));
  }
  return bytes;
}

static void hex(const char* value) {
  if (!value) {
    printf("\t-");
    return;
  }
  printf("\t=");
  for (const unsigned char* byte = reinterpret_cast<const unsigned char*>(value); *byte; ++byte) {
    printf("%02x", *byte);
  }
}

int main() {
  static char line[1 << 16];
  while (fgets(line, sizeof(line), stdin)) {
    line[strcspn(line, "\n")] = 0;
    char* space = strchr(line, ' ');
    if (!space) {
      printf("bad input\n");
      continue;
    }
    *space = 0;
    if (!strcmp(line, "wifi")) {
      std::string arguments = unhex(space + 1);
      char* buffer = static_cast<char*>(malloc(arguments.size() + 1));
      memcpy(buffer, arguments.c_str(), arguments.size() + 1);
      WifiFields fields;
      const char* problem = parse_wifi_fields(buffer, fields);
      if (problem) {
        printf("error\t%s\n", problem);
      } else {
        printf("ok");
        hex(fields.ssid);
        hex(fields.password);
        hex(fields.identity);
        hex(fields.anonymous);
        hex(fields.domain);
        printf("\n");
      }
      free(buffer);
    } else if (!strcmp(line, "ca")) {
      char* rest = space + 1;
      char* gap = strchr(rest, ' ');
      size_t staged = strtoul(rest, nullptr, 10);
      std::string ca_line = gap ? unhex(gap + 1) : "";
      const char* problem = check_ca_line(ca_line.c_str(), staged);
      if (problem) printf("error\t%s\n", problem);
      else printf("ok\n");
    } else if (!strcmp(line, "record")) {
      WifiRecord record = {};
      std::string values[WIFI_RECORD_FIELDS];
      char* cursor = space + 1;
      for (int i = 0; i < WIFI_RECORD_FIELDS; ++i) {
        char* comma = strchr(cursor, ',');
        if (comma) *comma = 0;
        values[i] = unhex(cursor);
        record.field[i] = values[i].c_str();
        cursor = comma ? comma + 1 : cursor + strlen(cursor);
      }
      unsigned char encoded[WIFI_RECORD_MAX];
      size_t size = encode_wifi_record(record, encoded, sizeof(encoded));
      if (!size) {
        printf("error\ttoo long\n");
      } else {
        printf("ok\t");
        for (size_t i = 0; i < size; ++i) printf("%02x", encoded[i]);
        printf("\n");
      }
    } else if (!strcmp(line, "decode")) {
      std::string bytes = unhex(space + 1);
      unsigned char* data = static_cast<unsigned char*>(malloc(bytes.size() + 1));
      memcpy(data, bytes.data(), bytes.size());
      WifiRecord record;
      const char* problem = decode_wifi_record(data, bytes.size(), record);
      if (problem) {
        printf("error\t%s\n", problem);
      } else {
        printf("ok");
        for (int i = 0; i < WIFI_RECORD_FIELDS; ++i) hex(record.field[i]);
        printf("\n");
      }
      free(data);
    } else if (!strcmp(line, "retry")) {
      WifiRetryInput input = {};
      unsigned matches = 0;
      sscanf(space + 1, "%lu %lu %lu %lu %u", &input.since_event, &input.since_begin,
             &input.quiet_wait, &input.restart_wait, &matches);
      input.driver_matches = matches;
      WifiRetry retry = wifi_retry(input);
      printf("%s\n", retry == WifiRetry::wait ? "wait" : retry == WifiRetry::reconnect ? "reconnect" : "restart");
    } else if (!strcmp(line, "cakey")) {
      std::string pem = unhex(space + 1);
      char key[WIFI_CA_KEY_SIZE];
      wifi_ca_key(pem.data(), pem.size(), key);
      printf("%s\t%d\n", key, is_wifi_ca_key(key));
    } else {
      printf("bad input\n");
    }
    fflush(stdout);
  }
  return 0;
}
