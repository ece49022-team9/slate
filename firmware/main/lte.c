#include "slate_netif.inc"

#ifdef CONFIG_LTE_NETIF_ALLOW_TX
#error "Only the disabled NoModem interface is available"
#endif

esp_err_t slate_lte_start(void) {
    const struct lte_netif_config config = {.allow_tx = false};
    esp_netif_t *netif = lte_netif_create(&config);
    if (!netif) return ESP_ERR_NO_MEM;
    return lte_netif_start(netif);
}
