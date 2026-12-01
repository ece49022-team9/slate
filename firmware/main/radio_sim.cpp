#include <Arduino.h>
#include <atomic>
#include "console.h"
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "ethernet.h"
#include "radio.h"

struct FakeNetwork {
  const char* ssid;
  int8_t rssi;
  uint8_t channel;
  SetupSecurity security;
  const char* password;
};

static const FakeNetwork NETWORKS[] = {
    {"Home", -48, 6, SetupSecurity::WPA2, "correct horse"},
    {"eduroam", -60, 1, SetupSecurity::ENTERPRISE, "purdue"},
    {"Sudarshan\xe2\x80\x99s iPhone", -55, 11, SetupSecurity::WPA2, "correct horse"},
    {"Cafe Guest", -70, 6, SetupSecurity::OPEN, ""},
    {"Far Away", -88, 3, SetupSecurity::WPA2, nullptr},
};
static constexpr int64_t RETRY_US = 2000000;
const bool RADIO_SIMULATED = true;

static RadioListener listener;
static esp_timer_handle_t failing;
static std::atomic<int> joined{-1};
static std::atomic<bool> up{false};
static std::atomic<bool> ap_active{false};
static std::atomic<unsigned> failure{0};
static char login_ssid[WIFI_SSID_MAX + 1];
static char login_password[WIFI_EAP_PASSWORD_MAX + 1];
static bool login_enterprise;

static void fail_again(void*) {
  unsigned reason = failure.load();
  if (reason && listener) listener(RadioEvent::DOWN, reason);
}

static void network_event(void*, esp_event_base_t base, int32_t event, void*) {
  if (joined.load() < 0) return;
  char address[16];
  bool addressed = (base == IP_EVENT && event == IP_EVENT_ETH_GOT_IP) ||
                   (base == ETH_EVENT && event == ETHERNET_EVENT_CONNECTED &&
                    ethernet_address(address, sizeof(address)));
  if (addressed) {
    if (!up.exchange(true) && listener) listener(RadioEvent::UP, 0);
  } else if (base == ETH_EVENT && (event == ETHERNET_EVENT_DISCONNECTED || event == ETHERNET_EVENT_STOP)) {
    if (up.exchange(false) && listener) listener(RadioEvent::DOWN, 8);
  }
}

void radio_listen(RadioListener callback) {
  listener = callback;
  esp_timer_create_args_t timer = {};
  timer.callback = fail_again;
  timer.name = "fake-radio";
  ESP_ERROR_CHECK(esp_timer_create(&timer, &failing));
  ESP_ERROR_CHECK(esp_event_handler_register(ETH_EVENT, ESP_EVENT_ANY_ID, network_event, nullptr));
  ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_GOT_IP, network_event, nullptr));
  console_line("slate.net: simulated Wi-Fi radio");
}

void radio_on() {}

static void stop_failing() {
  failure.store(0);
  if (failing) esp_timer_stop(failing);
}

void radio_off() {
  stop_failing();
  if (joined.exchange(-1) >= 0 && up.exchange(false) && listener) listener(RadioEvent::DOWN, 8);
}

int radio_scan(SetupNetwork* networks, int capacity) {
  int count = 0;
  for (const FakeNetwork& fake : NETWORKS) {
    if (count == capacity) break;
    SetupNetwork& network = networks[count++];
    network = {};
    network.ssid_length = uint8_t(strlen(fake.ssid));
    memcpy(network.ssid, fake.ssid, network.ssid_length);
    network.rssi = fake.rssi;
    network.channel = fake.channel;
    network.security = fake.security;
  }
  return count;
}

static unsigned outcome(int index) {
  if (index < 0) return 201;
  const FakeNetwork& network = NETWORKS[index];
  bool enterprise_network = network.security == SetupSecurity::ENTERPRISE;
  if (login_enterprise != enterprise_network) return 210;
  if (network.security == SetupSecurity::OPEN) return *login_password ? 211 : 0;
  if (enterprise_network) return strcmp(login_password, network.password) ? 23 : 0;
  return network.password && !strcmp(login_password, network.password) ? 0 : 15;
}

static void attempt() {
  stop_failing();
  int index = -1;
  for (int i = 0; i < int(sizeof(NETWORKS) / sizeof(NETWORKS[0])); ++i) {
    if (!strcmp(NETWORKS[i].ssid, login_ssid)) index = i;
  }
  unsigned reason = outcome(index);
  if (reason) {
    failure.store(reason);
    esp_timer_start_periodic(failing, RETRY_US);
    return;
  }
  joined.store(index);
  if (listener) listener(RadioEvent::ASSOCIATED, 0);
  char address[16];
  if (!ethernet_address(address, sizeof(address))) ethernet_start();
  else if (!up.exchange(true) && listener) listener(RadioEvent::UP, 0);
}

bool radio_join(const RadioLogin& login) {
  radio_off();
  strlcpy(login_ssid, login.ssid, sizeof(login_ssid));
  strlcpy(login_password, login.password ? login.password : "", sizeof(login_password));
  login_enterprise = login.identity && *login.identity;
  attempt();
  return true;
}

void radio_reconnect() {
  if (!up.load() && login_ssid[0]) attempt();
}

void radio_retry_on_its_own(bool) {}

bool radio_network(char ssid[WIFI_SSID_MAX + 1]) {
  int index = joined.load();
  if (index < 0 || !up.load()) return false;
  strlcpy(ssid, NETWORKS[index].ssid, WIFI_SSID_MAX + 1);
  return true;
}

void radio_configured_network(char ssid[WIFI_SSID_MAX + 1]) {
  strlcpy(ssid, login_ssid, WIFI_SSID_MAX + 1);
}

int radio_rssi() {
  int index = joined.load();
  return index >= 0 && up.load() ? NETWORKS[index].rssi : 0;
}

bool radio_address(char* out, size_t capacity) {
  return joined.load() >= 0 && up.load() && ethernet_address(out, capacity);
}

void radio_prefer_public_dns() {}

void radio_mac(uint8_t mac[6]) {
  static const uint8_t SIMULATED[6] = {0x02, 0x51, 0xa7, 0xe5, 0x00, 0x01};
  memcpy(mac, SIMULATED, sizeof(SIMULATED));
}

bool radio_behind_portal() {
  int index = joined.load();
  return index >= 0 && NETWORKS[index].security == SetupSecurity::OPEN;
}

bool radio_ap_start(const char* ssid, const char*) {
  if (!ethernet_start()) {
    console_line("slate.portal: simulated ap ethernet start failed");
    return false;
  }
  ap_active.store(true);
  console_printf("slate.portal: ap %s ready on simulated interface\n", ssid);
  return true;
}

void radio_ap_stop() {
  if (!ap_active.exchange(false)) return;
  console_line("slate.portal: ap stopped");
}

bool radio_ap_active() { return ap_active.load(); }
