#pragma once
#include <stdint.h>

void ble_setup_boot(bool requested);
using BleSetupCommandHandler = bool (*)(const char* line);
void ble_setup_start(BleSetupCommandHandler handler = nullptr);
void ble_setup_report();
void ble_setup_status(const char* line);
void ble_setup_finish();
void ble_setup_restart();
bool ble_setup_active();
bool ble_setup_connected();
uint32_t ble_setup_disconnected_at();
bool ble_setup_hold_link();
void ble_setup_name(char out[11]);
