#include <Arduino.h>
#include <WiFi.h>
#include "console.h"
#include "esp_eap_client.h"
#include "esp_mac.h"
#include "esp_wifi.h"
#include "radio.h"

const bool RADIO_SIMULATED = false;

static RadioListener listener;
static bool eap_configured;
static bool ap_active;
static char* active_ca;

static SetupSecurity security(wifi_auth_mode_t mode) {
  switch (mode) {
    case WIFI_AUTH_OPEN: return SetupSecurity::OPEN;
    case WIFI_AUTH_WEP: return SetupSecurity::WEP;
    case WIFI_AUTH_WPA_PSK: return SetupSecurity::WPA;
    case WIFI_AUTH_WPA2_PSK:
    case WIFI_AUTH_WPA_WPA2_PSK: return SetupSecurity::WPA2;
    case WIFI_AUTH_WPA3_PSK:
    case WIFI_AUTH_WPA3_EXT_PSK: return SetupSecurity::WPA3;
    case WIFI_AUTH_WPA2_WPA3_PSK:
    case WIFI_AUTH_WPA3_EXT_PSK_MIXED_MODE: return SetupSecurity::WPA2_WPA3;
    case WIFI_AUTH_ENTERPRISE:
    case WIFI_AUTH_WPA3_ENTERPRISE:
    case WIFI_AUTH_WPA2_WPA3_ENTERPRISE:
    case WIFI_AUTH_WPA3_ENT_192:
    case WIFI_AUTH_WPA_ENTERPRISE: return SetupSecurity::ENTERPRISE;
    default: return SetupSecurity::OTHER;
  }
}

void radio_listen(RadioListener callback) {
  WiFi.persistent(false);
  listener = callback;
  WiFi.onEvent([](arduino_event_id_t event, arduino_event_info_t info) {
    if (!listener) return;
    if (event == ARDUINO_EVENT_WIFI_STA_CONNECTED) listener(RadioEvent::ASSOCIATED, 0);
    else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) listener(RadioEvent::UP, 0);
    else if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
      listener(RadioEvent::DOWN, info.wifi_sta_disconnected.reason);
    }
  });
}

void radio_on() {
  WiFi.mode(ap_active ? WIFI_AP_STA : WIFI_STA);
  WiFi.setTxPower(WIFI_POWER_15dBm);
}

void radio_off() {
  if (ap_active) {
    WiFi.disconnect(false);
    return;
  }
  if (WiFi.getMode() != WIFI_OFF) WiFi.disconnect(true);
}

int radio_scan(SetupNetwork* networks, int capacity) {
  if (WiFi.getMode() == WIFI_OFF) radio_on();
  int found = WiFi.scanNetworks(false, false, false, 120);
  if (found < 0) {
    WiFi.disconnect();
    found = WiFi.scanNetworks(false, false, false, 120);
  }
  if (found < 0) {
    console_printf("slate.net: scan failed %d\n", found);
    return -1;
  }
  int kept = 0;
  for (int i = 0; i < found && kept < capacity; ++i) {
    String ssid = WiFi.SSID(i);
    SetupNetwork& network = networks[kept++];
    network = {};
    network.ssid_length = uint8_t(std::min<size_t>(ssid.length(), WIFI_SSID_MAX));
    memcpy(network.ssid, ssid.c_str(), network.ssid_length);
    network.rssi = int8_t(WiFi.RSSI(i));
    network.channel = uint8_t(WiFi.channel(i));
    network.security = security(WiFi.encryptionType(i));
  }
  WiFi.scanDelete();
  return kept;
}

static esp_err_t sign_in_enterprise(const RadioLogin& login) {
  if (login.ca_length > WIFI_CA_MAX) return ESP_ERR_INVALID_SIZE;
  eap_configured = true;
  const char* outer = *login.anonymous ? login.anonymous : login.identity;
  esp_err_t result = esp_eap_client_set_identity(reinterpret_cast<const unsigned char*>(outer),
                                                 strlen(outer));
  if (result == ESP_OK) {
    result = esp_eap_client_set_username(reinterpret_cast<const unsigned char*>(login.identity),
                                         strlen(login.identity));
  }
  if (result == ESP_OK) {
    result = esp_eap_client_set_password(reinterpret_cast<const unsigned char*>(login.password),
                                         strlen(login.password));
  }
  if (result == ESP_OK) result = esp_eap_client_set_eap_methods(ESP_EAP_TYPE_PEAP);
  if (result == ESP_OK && login.ca_length) {
    active_ca = static_cast<char*>(malloc(login.ca_length + 1));
    if (!active_ca) return ESP_ERR_NO_MEM;
    memcpy(active_ca, login.ca, login.ca_length);
    active_ca[login.ca_length] = 0;
    result = esp_eap_client_set_ca_cert(reinterpret_cast<const unsigned char*>(active_ca),
                                        login.ca_length + 1);
  }
  if (result == ESP_OK && *login.domain) result = esp_eap_client_set_domain_name(login.domain);
  if (result == ESP_OK) result = esp_wifi_sta_enterprise_enable();
  return result;
}

bool radio_join(const RadioLogin& login) {
  if (eap_configured) {
    esp_err_t result = esp_wifi_sta_enterprise_disable();
    if (result != ESP_OK) {
      console_printf("slate.net: enterprise sign-in reset failed %s\n", esp_err_to_name(result));
      return false;
    }
    free(active_ca);
    active_ca = nullptr;
    eap_configured = false;
  }
  bool enterprise = login.identity && *login.identity;
  WiFi.setAutoReconnect(login.retry_on_its_own && !enterprise);
  if (!enterprise) {
    if (WiFi.begin(login.ssid, login.password) == WL_CONNECT_FAILED) {
      console_printf("slate.net: Wi-Fi did not take %s; restarting Wi-Fi later\n", login.ssid);
    }
    return true;
  }
  esp_err_t result = sign_in_enterprise(login);
  if (result != ESP_OK) {
    console_printf("slate.net: enterprise sign-in setup failed %s\n", esp_err_to_name(result));
    return false;
  }
  if (WiFi.begin(login.ssid, nullptr, 0, nullptr, false) == WL_CONNECT_FAILED) {
    console_printf("slate.net: Wi-Fi did not take %s; restarting Wi-Fi later\n", login.ssid);
  }
  wifi_config_t config;
  result = esp_wifi_get_config(WIFI_IF_STA, &config);
  if (result == ESP_OK) {
    config.sta.threshold.authmode = WIFI_AUTH_WPA2_ENTERPRISE;
    result = esp_wifi_set_config(WIFI_IF_STA, &config);
  }
  if (result == ESP_OK) result = esp_wifi_connect();
  if (result != ESP_OK) {
    console_printf("slate.net: enterprise join failed %s\n", esp_err_to_name(result));
    return false;
  }
  return true;
}

void radio_reconnect() { WiFi.reconnect(); }

void radio_retry_on_its_own(bool retry) { WiFi.setAutoReconnect(retry); }

bool radio_network(char ssid[WIFI_SSID_MAX + 1]) {
  if (WiFi.status() != WL_CONNECTED) return false;
  strlcpy(ssid, WiFi.SSID().c_str(), WIFI_SSID_MAX + 1);
  return true;
}

void radio_configured_network(char ssid[WIFI_SSID_MAX + 1]) {
  ssid[0] = 0;
  wifi_config_t config;
  if (esp_wifi_get_config(WIFI_IF_STA, &config) != ESP_OK) return;
  const char* name = reinterpret_cast<const char*>(config.sta.ssid);
  size_t length = strnlen(name, sizeof(config.sta.ssid));
  if (length > WIFI_SSID_MAX) length = WIFI_SSID_MAX;
  memcpy(ssid, name, length);
  ssid[length] = 0;
}

int radio_rssi() { return WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0; }

bool radio_address(char* out, size_t capacity) {
  if (WiFi.status() != WL_CONNECTED) return false;
  strlcpy(out, WiFi.localIP().toString().c_str(), capacity);
  return true;
}

void radio_prefer_public_dns() {
  IPAddress primary(1, 1, 1, 1);
  IPAddress offered = WiFi.dnsIP(0);
  if (offered == primary) return;
  WiFi.setDNS(primary, offered != IPAddress() ? offered : IPAddress(8, 8, 8, 8));
}

bool radio_behind_portal() { return false; }

void radio_mac(uint8_t mac[6]) { esp_read_mac(mac, ESP_MAC_WIFI_STA); }

bool radio_ap_start(const char* ssid, const char* password) {
  ap_active = true;
  WiFi.mode(WIFI_AP_STA);
  WiFi.setTxPower(WIFI_POWER_15dBm);
  WiFi.softAPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1), IPAddress(255, 255, 255, 0));
  bool ok = WiFi.softAP(ssid, password, 1, 0, 2);
  if (!ok) {
    ap_active = false;
    console_line("slate.portal: softap start failed");
    return false;
  }
  console_printf("slate.portal: ap %s ready on 192.168.4.1\n", ssid);
  return true;
}

void radio_ap_stop() {
  if (!ap_active) return;
  ap_active = false;
  WiFi.softAPdisconnect(true);
  WiFi.mode(WIFI_STA);
  console_line("slate.portal: ap stopped");
}

bool radio_ap_active() { return ap_active; }
