#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <vector>
#include "setup_line.h"

static std::string unhex(const char* text) {
  std::string bytes;
  for (size_t i = 0; text[i] && text[i + 1]; i += 2) {
    char pair[3] = {text[i], text[i + 1], 0};
    bytes.push_back(static_cast<char>(strtoul(pair, nullptr, 16)));
  }
  return bytes;
}

static void hex(const void* data, size_t size) {
  const unsigned char* bytes = static_cast<const unsigned char*>(data);
  for (size_t i = 0; i < size; ++i) printf("%02x", bytes[i]);
}

static void field(const char* value) {
  if (!value) {
    printf("\t-");
    return;
  }
  printf("\t=");
  hex(value, strlen(value));
}

static std::vector<std::string> split(const std::string& text, char separator) {
  std::vector<std::string> parts;
  size_t start = 0;
  for (;;) {
    size_t at = text.find(separator, start);
    parts.push_back(text.substr(start, at == std::string::npos ? std::string::npos : at - start));
    if (at == std::string::npos) return parts;
    start = at + 1;
  }
}

static SetupLineBuffer stream;

int main() {
  static char line[1 << 17];
  while (fgets(line, sizeof(line), stdin)) {
    line[strcspn(line, "\n")] = 0;
    char* space = strchr(line, ' ');
    std::string argument = space ? space + 1 : "";
    if (space) *space = 0;
    if (!strcmp(line, "encode")) {
      std::string bytes = unhex(argument.c_str());
      std::vector<char> out(bytes.size() * 2 + 8);
      setup_b64_encode(reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size(), out.data(),
                       out.size());
      printf("ok\t%s\n", out.data());
    } else if (!strcmp(line, "decode")) {
      std::string text = unhex(argument.c_str());
      std::vector<uint8_t> out(text.size() + 1);
      size_t size = 0;
      if (setup_b64_decode(text.data(), text.size(), out.data(), out.size(), size)) {
        printf("ok\t");
        hex(out.data(), size);
        printf("\n");
      } else {
        printf("error\tinvalid\n");
      }
    } else if (!strcmp(line, "scan")) {
      std::vector<SetupNetwork> networks;
      if (!argument.empty()) {
        for (const std::string& entry : split(argument, ';')) {
          std::vector<std::string> parts = split(entry, ',');
          SetupNetwork network = {};
          std::string ssid = unhex(parts[0].c_str());
          network.ssid_length = uint8_t(ssid.size());
          memcpy(network.ssid, ssid.data(), ssid.size() < WIFI_SSID_MAX ? ssid.size() : WIFI_SSID_MAX);
          network.rssi = int8_t(atoi(parts[1].c_str()));
          network.security = SetupSecurity(atoi(parts[2].c_str()));
          network.channel = uint8_t(atoi(parts[3].c_str()));
          networks.push_back(network);
        }
      }
      int count = setup_select_networks(networks.data(), int(networks.size()));
      printf("ok");
      for (int i = 0; i < count; ++i) {
        char out[96];
        setup_format_network(networks[i], out, sizeof(out));
        printf("\t%s", out);
      }
      printf("\n");
    } else if (!strcmp(line, "join")) {
      std::string arguments = unhex(argument.c_str());
      SetupJoin* join = static_cast<SetupJoin*>(malloc(sizeof(SetupJoin)));
      const char* problem = setup_parse_join(arguments.c_str(), *join);
      if (problem) {
        printf("error\t%s\n", problem);
      } else {
        printf("ok");
        field(join->fields.ssid);
        field(join->fields.password);
        field(join->fields.identity);
        field(join->fields.anonymous);
        field(join->fields.domain);
        printf("\n");
      }
      free(join);
    } else if (!strcmp(line, "name")) {
      char name[WIFI_SSID_MAX + 1];
      const char* problem = setup_parse_name(unhex(argument.c_str()).c_str(), name);
      if (problem) printf("error\t%s\n", problem);
      else {
        printf("ok\t");
        hex(name, strlen(name));
        printf("\n");
      }
    } else if (!strcmp(line, "watch")) {
      std::vector<std::string> parts = split(argument, ' ');
      JoinWatch watch;
      join_watch_start(watch, parts[0] == "1", atoi(parts[1].c_str()));
      JoinFailure failure = JoinFailure::NONE;
      int at = -1;
      for (size_t i = 2; i < parts.size() && failure == JoinFailure::NONE; ++i) {
        if (parts[i] == "up") {
          watch.associated = true;
        } else if (parts[i] == "deadline") {
          failure = join_watch_deadline(watch);
          at = int(i) - 2;
        } else {
          failure = join_watch_disconnect(watch, unsigned(atoi(parts[i].c_str())));
          at = int(i) - 2;
        }
      }
      printf("ok\t%s\t%d\t%s\n", join_failure_name(failure), failure == JoinFailure::NONE ? -1 : at,
             join_failure_text(failure));
    } else if (!strcmp(line, "hello")) {
      std::vector<std::string> parts = split(argument, ' ');
      std::string mac = unhex(parts[1].c_str());
      std::string ssid = unhex(parts[4].c_str());
      char out[256];
      setup_format_hello(out, sizeof(out), parts[0].c_str(),
                         reinterpret_cast<const uint8_t*>(mac.data()), parts[2] == "1",
                         parts[3] == "1", ssid.c_str());
      char id[13];
      setup_hardware_id(reinterpret_cast<const uint8_t*>(mac.data()), id);
      printf("ok\t%s\t%s\n", out, id);
    } else if (!strcmp(line, "link")) {
      std::vector<std::string> parts = split(argument, ' ');
      char url[SETUP_URL_MAX];
      const char* problem =
          setup_link_url(unhex(parts[1].c_str()).c_str(), parts[0] == "1", url, sizeof(url));
      if (problem) printf("error\t%s\n", problem);
      else printf("ok\t%s\n", url);
    } else if (!strcmp(line, "show")) {
      char out[65];
      setup_display_name(unhex(argument.c_str()).c_str(), out, sizeof(out));
      printf("ok\t");
      hex(out, strlen(out));
      printf("\n");
    } else if (!strcmp(line, "feed")) {
      std::string bytes = unhex(argument.c_str());
      const uint8_t* at = reinterpret_cast<const uint8_t*>(bytes.data());
      size_t count = bytes.size();
      printf("ok");
      for (;;) {
        SetupLineResult result = setup_line_take(stream, at, count);
        if (result == SetupLineResult::PARTIAL) break;
        if (result == SetupLineResult::LINE) {
          printf("\tline:");
          hex(stream.data, strlen(stream.data));
          setup_line_clear(stream);
        } else {
          printf(result == SetupLineResult::TOO_LONG ? "\tlong" : "\tinvalid");
        }
      }
      printf("\n");
    } else {
      printf("bad input\n");
    }
    fflush(stdout);
  }
  return 0;
}
