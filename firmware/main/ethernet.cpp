#include <Arduino.h>
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "ethernet.h"

static esp_eth_handle_t ethernet;
static esp_netif_t* ethernet_netif;
static bool started;

bool ethernet_start() {
#if CONFIG_ETH_USE_OPENETH
  if (started) return true;
  if (!ethernet) {
    esp_netif_config_t netif_config = ESP_NETIF_DEFAULT_ETH();
    ethernet_netif = esp_netif_new(&netif_config);
    eth_mac_config_t mac_config = ETH_MAC_DEFAULT_CONFIG();
    mac_config.flags |= ETH_MAC_FLAG_PIN_TO_CORE;
    eth_phy_config_t phy_config = ETH_PHY_DEFAULT_CONFIG();
    phy_config.phy_addr = 1;
    phy_config.reset_gpio_num = -1;
    esp_eth_mac_t* mac = esp_eth_mac_new_openeth(&mac_config);
    esp_eth_phy_t* phy = esp_eth_phy_new_dp83848(&phy_config);
    if (!ethernet_netif || !mac || !phy) {
      Serial.println("slate.net: ethernet allocation failed");
      if (mac) mac->del(mac);
      if (phy) phy->del(phy);
      if (ethernet_netif) esp_netif_destroy(ethernet_netif);
      ethernet_netif = nullptr;
      return false;
    }
    esp_eth_config_t config = ETH_DEFAULT_CONFIG(mac, phy);
    esp_err_t result = esp_eth_driver_install(&config, &ethernet);
    if (result != ESP_OK) {
      Serial.printf("slate.net: ethernet install failed %s\n", esp_err_to_name(result));
      mac->del(mac);
      phy->del(phy);
      esp_netif_destroy(ethernet_netif);
      ethernet_netif = nullptr;
      ethernet = nullptr;
      return false;
    }
    ESP_ERROR_CHECK(esp_netif_attach(ethernet_netif, esp_eth_new_netif_glue(ethernet)));
  }
  esp_err_t result = esp_eth_start(ethernet);
  started = result == ESP_OK;
  if (!started) {
    Serial.printf("slate.net: ethernet start failed %s\n", esp_err_to_name(result));
    return false;
  }
  result = esp_netif_dhcpc_start(ethernet_netif);
  if (result != ESP_OK && result != ESP_ERR_ESP_NETIF_DHCP_ALREADY_STARTED) {
    Serial.printf("slate.net: ethernet DHCP start failed %s\n", esp_err_to_name(result));
  }
  return true;
#else
  Serial.println("slate.net: simulator Ethernet unavailable; provision Wi-Fi on this board");
  return false;
#endif
}

void ethernet_stop() {
  if (!started) return;
  esp_eth_stop(ethernet);
  esp_netif_dhcpc_stop(ethernet_netif);
  esp_netif_ip_info_t none = {};
  esp_netif_set_ip_info(ethernet_netif, &none);
  started = false;
}

bool ethernet_address(char* out, size_t capacity) {
  esp_netif_ip_info_t info{};
  if (!started || !ethernet_netif || esp_netif_get_ip_info(ethernet_netif, &info) != ESP_OK ||
      !info.ip.addr) {
    return false;
  }
  snprintf(out, capacity, IPSTR, IP2STR(&info.ip));
  return true;
}
