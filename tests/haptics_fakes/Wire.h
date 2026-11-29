#pragma once
#include <Arduino.h>
struct TwoWire {
  bool ok = true;
  int sda = -1, scl = -1;
  bool begin(int data, int clock) { sda = data; scl = clock; return ok; }
  void setTimeOut(uint16_t) {}
};
extern TwoWire Wire;
