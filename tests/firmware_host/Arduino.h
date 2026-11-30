#pragma once
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

class HostSerial {
 public:
  std::string printed;

  size_t write(uint8_t value) {
    printed.push_back(char(value));
    return 1;
  }

  size_t write(const uint8_t* data, size_t length) {
    printed.append(reinterpret_cast<const char*>(data), length);
    return length;
  }

  size_t print(const char* text) {
    printed += text;
    return std::strlen(text);
  }

  size_t println(const char* text = "") {
    printed += text;
    printed += "\n";
    return std::strlen(text) + 1;
  }

  int printf(const char* format, ...) {
    char buffer[1024];
    va_list arguments;
    va_start(arguments, format);
    int length = std::vsnprintf(buffer, sizeof(buffer), format, arguments);
    va_end(arguments);
    printed += buffer;
    return length;
  }
};

extern HostSerial Serial;
