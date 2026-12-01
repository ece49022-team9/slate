#pragma once
#include <Arduino.h>
#include <stddef.h>
#include <stdint.h>
#include "setup_line.h"

struct PortalInfo {
  char name[11];
  char mac[18];
  char hardware_id[13];
  bool linked;
  bool online;
  char ssid[WIFI_SSID_MAX + 1];
};

struct PortalStatus {
  char state[24];
  char detail[96];
  char ip[16];
};

struct PortalJoinRequest {
  char ssid[WIFI_SSID_MAX + 1];
  char password[WIFI_EAP_PASSWORD_MAX + 1];
  char identity[WIFI_IDENTITY_MAX + 1];
  char anonymous[WIFI_IDENTITY_MAX + 1];
  char domain[WIFI_DOMAIN_MAX + 1];
  char origin[SETUP_URL_MAX];
  char claim_code[129];
  String ca;
};

struct PortalCallbacks {
  void (*info)(PortalInfo& out);
  int (*scan)(SetupNetwork* networks, int capacity);
  bool (*join)(const PortalJoinRequest& request, char* error, size_t error_capacity);
  void (*status)(PortalStatus& out);
};

bool portal_setup_start(const char* name, const PortalCallbacks& callbacks);
void portal_setup_stop();
bool portal_setup_active();
void portal_setup_password(char out[9]);
int portal_http_post(const char* endpoint, const char* json_body, const char* ca_pem);
