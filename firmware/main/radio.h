#pragma once
#include <stddef.h>
#include "setup_line.h"

struct RadioLogin {
  const char* ssid;
  const char* password;
  const char* identity;
  const char* anonymous;
  const char* domain;
  const char* ca;
  size_t ca_length;
  bool retry_on_its_own;
};

enum class RadioEvent : uint8_t { ASSOCIATED, UP, DOWN };
using RadioListener = void (*)(RadioEvent event, unsigned reason);

extern const bool RADIO_SIMULATED;

void radio_listen(RadioListener listener);
void radio_on();
void radio_off();
int radio_scan(SetupNetwork* networks, int capacity);
bool radio_join(const RadioLogin& login);
void radio_reconnect();
void radio_retry_on_its_own(bool retry);
bool radio_network(char ssid[WIFI_SSID_MAX + 1]);
void radio_configured_network(char ssid[WIFI_SSID_MAX + 1]);
int radio_rssi();
bool radio_address(char* out, size_t capacity);
void radio_prefer_public_dns();
bool radio_behind_portal();
void radio_mac(uint8_t mac[6]);
bool radio_ap_start(const char* ssid, const char* password);
void radio_ap_stop();
bool radio_ap_active();
