#include <stdio.h>
#include "esp_heap_caps.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "scan.h"

esp_err_t slate_lte_start(void);

static void test(void *arg) {
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    const esp_netif_config_t config = ESP_NETIF_DEFAULT_WIFI_STA();
    esp_netif_t *prior = esp_netif_new(&config);
    if (!prior) abort();
    ESP_ERROR_CHECK(esp_netif_set_default_netif(prior));
    size_t free = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
    for (int i = 0; i < 3; i++) {
        esp_err_t result = slate_lte_start();
        esp_netif_t *lte = esp_netif_get_handle_from_ifkey("LTE_DEF");
        if (!lte || result != ESP_ERR_NOT_ALLOWED || esp_netif_is_netif_up(lte) ||
            esp_netif_get_default_netif() != prior) abort();
        printf("LTE refused, route unchanged, internal heap delta %d\n",
               (int)free - (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
    }
    int32_t range[2];
    if (!scan_range(4, range) || range[0] != 2110000 || range[1] != 2155000) abort();
    if (!scan_range(66, range) || range[0] != 2110000 || range[1] != 2200000) abort();
    if (!scan_range(3, range) || range[0] != 1840000 || range[1] != 1880000) abort();
    if (scan_range(99, range)) abort();
    if (scan_init()) abort();
    scan_selftest();
    puts("SLATE DONE");
    fflush(stdout);
    vTaskDelete(NULL);
}

void app_main(void) {
    if (xTaskCreatePinnedToCore(test, "test", 16384, NULL, 5, NULL, 1) != pdPASS) abort();
}
