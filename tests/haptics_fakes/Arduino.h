#pragma once
#include <array>
#include <cassert>
#include <cstdint>
#include <string>
#define OUTPUT 2
#define LOW 0
#define HIGH 1
extern uint32_t fake_now;
extern std::array<int, 64> fake_levels;
inline uint32_t millis() { return fake_now; }
inline void delay(uint32_t ms) { fake_now += ms; }
inline void pinMode(int, int) {}
inline void digitalWrite(int pin, int value) { fake_levels.at(pin) = value; }
struct FakeSerial {
  std::string output;
  void println(const char* value) { output += std::string(value) + "\n"; }
};
extern FakeSerial Serial;
