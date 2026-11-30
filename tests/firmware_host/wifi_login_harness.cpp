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
    } else {
      printf("bad input\n");
    }
    fflush(stdout);
  }
  return 0;
}
