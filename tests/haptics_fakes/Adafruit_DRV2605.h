#pragma once
#include <Wire.h>
#include <vector>
#define DRV2605_MODE_INTTRIG 0x00
#define DRV2605_REG_MODE 0x01
struct FakeDrv {
  bool present = true;
  bool erm = false, standby = false;
  int library = -1;
  int stops = 0;
  uint8_t slot0 = 0;
  std::vector<uint8_t> played;
};
extern FakeDrv fake_drv;
struct Adafruit_DRV2605 {
  bool begin(TwoWire* wire) { assert(wire->sda >= 0 && fake_levels.at(7) == HIGH); return fake_drv.present; }
  void useERM() { fake_drv.erm = true; }
  void selectLibrary(uint8_t lib) { fake_drv.library = lib; }
  void setMode(uint8_t) {}
  void setWaveform(uint8_t slot, uint8_t w) { if (slot == 0) fake_drv.slot0 = w; }
  void go() { fake_drv.played.push_back(fake_drv.slot0); }
  void stop() { ++fake_drv.stops; }
  void writeRegister8(uint8_t reg, uint8_t value) { if (reg == DRV2605_REG_MODE) fake_drv.standby = value & 0x40; }
};
