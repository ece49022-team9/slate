#include <Arduino.h>
#include <algorithm>
#include <atomic>
#include <cstring>
#include "console.h"
#include "sdkconfig.h"
#ifndef SLATE_SPEAKER_TEST
#include "esp32-hal-alloc-ble-mem.h"
#endif
#if CONFIG_BT_CONTROLLER_ENABLED
#include "esp_bt.h"
#endif
#include "esp_attr.h"
#include "esp_system.h"
#include "esp_random.h"
#include "esp_mac.h"
#include "driver/uart.h"
#include "freertos/message_buffer.h"
#include "freertos/stream_buffer.h"
#include "host/ble_hs.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "ble_setup.h"
#ifndef SLATE_BRINGUP
#include "cloud.h"
#endif
#include "display.h"
#include "setup_line.h"

#if CONFIG_BT_CONTROLLER_DISABLED
extern "C" int __wrap_hal_uart_close(int port) {
  TaskHandle_t receiver = xTaskGetHandle("hci_uart_rx_tas");
  if (receiver) vTaskDelete(receiver);
  esp_err_t result = uart_driver_delete(static_cast<uart_port_t>(port));
  if (result != ESP_OK) console_printf("slate.ble: hci uart close failed %d\n", result);
  return result == ESP_OK ? 0 : -1;
}
#endif

static std::atomic<bool> running{false};
static BleSetupCommandHandler command_handler;
static bool released;
static RTC_NOINIT_ATTR uint32_t setup_request;
static std::atomic<uint16_t> connection{BLE_HS_CONN_HANDLE_NONE};
static std::atomic<bool> subscribed{false};
static std::atomic<bool> link_held{false};
static std::atomic<uint32_t> disconnected_at{0};
static uint16_t status_handle;
static uint8_t address_type;
static char name[11];
static char status_line[192] = "ready";
static portMUX_TYPE status_lock = portMUX_INITIALIZER_UNLOCKED;
static SetupLineBuffer incoming;
static MessageBufferHandle_t writes;
static SemaphoreHandle_t receiver_done;
static std::atomic<uint8_t> generation{0};
static StreamBufferHandle_t outgoing;
static SemaphoreHandle_t outgoing_lock;
static TaskHandle_t sender_handle, receiver_handle;
static std::atomic<bool> sending{false};
static constexpr size_t OUTGOING_BYTES = 2048;
static constexpr size_t WRITE_MAX = 512;
static constexpr size_t WRITES_BYTES = 2 * (WRITE_MAX + 1 + sizeof(size_t));
static constexpr uint8_t STOP_RECEIVER = 0xff;
static constexpr int MSYS_RESERVE = 3;
static constexpr uint16_t SUPERVISION_TIMEOUT_10MS = 500;
static ble_uuid128_t service_uuid = BLE_UUID128_INIT(
    0x10, 0x4a, 0x0d, 0x1e, 0x2c, 0x8b, 0x5d, 0x9f,
    0x3e, 0x4c, 0x1b, 0x6a, 0x01, 0x00, 0x7e, 0x5a);
static ble_uuid128_t command_uuid = BLE_UUID128_INIT(
    0x10, 0x4a, 0x0d, 0x1e, 0x2c, 0x8b, 0x5d, 0x9f,
    0x3e, 0x4c, 0x1b, 0x6a, 0x02, 0x00, 0x7e, 0x5a);
static ble_uuid128_t status_uuid = BLE_UUID128_INIT(
    0x10, 0x4a, 0x0d, 0x1e, 0x2c, 0x8b, 0x5d, 0x9f,
    0x3e, 0x4c, 0x1b, 0x6a, 0x03, 0x00, 0x7e, 0x5a);

static void release_controller() {
#if CONFIG_BT_CONTROLLER_ENABLED
  esp_err_t result = esp_bt_controller_mem_release(ESP_BT_MODE_BTDM);
  if (result != ESP_OK) {
    console_printf("slate.ble: memory release failed %s\n", esp_err_to_name(result));
    return;
  }
  released = true;
#endif
}

static void run_line(const char* line) {
  bool accepted = true;
  if (command_handler) accepted = command_handler(line);
#ifndef SLATE_BRINGUP
  else cloud_provision(line);
#else
  else accepted = false;
#endif
  if (!accepted) ble_setup_status("error busy");
}

static int access(uint16_t, uint16_t, ble_gatt_access_ctxt* context, void*) {
  if (context->op == BLE_GATT_ACCESS_OP_READ_CHR) {
    char line[sizeof(status_line)];
    portENTER_CRITICAL(&status_lock);
    memcpy(line, status_line, sizeof(line));
    portEXIT_CRITICAL(&status_lock);
    return os_mbuf_append(context->om, line, strlen(line)) ? BLE_ATT_ERR_INSUFFICIENT_RES : 0;
  }
  unsigned length = OS_MBUF_PKTLEN(context->om);
  if (!length || length > WRITE_MAX) return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
  uint8_t chunk[WRITE_MAX + 1];
  chunk[0] = generation.load();
  if (ble_hs_mbuf_to_flat(context->om, chunk + 1, length, nullptr)) return BLE_ATT_ERR_UNLIKELY;
  size_t sent = xMessageBufferSend(writes, chunk, length + 1, 0);
  memset(chunk, 0, sizeof(chunk));
  if (sent != length + 1) {
    Serial.println("slate.ble: setup writes are backed up; refused a write");
    return BLE_ATT_ERR_INSUFFICIENT_RES;
  }
  return 0;
}

static void receive_task(void*) {
  uint8_t chunk[WRITE_MAX + 1];
  uint8_t current = STOP_RECEIVER;
  for (;;) {
    size_t size = xMessageBufferReceive(writes, chunk, sizeof(chunk), portMAX_DELAY);
    if (!size) continue;
    if (size == 1 && chunk[0] == STOP_RECEIVER) break;
    if (chunk[0] != generation.load()) {
      memset(chunk, 0, size);
      continue;
    }
    if (chunk[0] != current) {
      setup_line_clear(incoming);
      current = chunk[0];
    }
    const uint8_t* bytes = chunk + 1;
    size_t count = size - 1;
    for (;;) {
      SetupLineResult result = setup_line_take(incoming, bytes, count);
      if (result == SetupLineResult::PARTIAL) break;
      if (result == SetupLineResult::LINE) {
        run_line(incoming.data);
        setup_line_clear(incoming);
      } else if (result == SetupLineResult::TOO_LONG) {
        Serial.println("slate.ble: dropped a line over 767 bytes");
        ble_setup_status("error length");
      } else {
        Serial.println("slate.ble: dropped a line that is not UTF-8 text");
        ble_setup_status("error encoding");
      }
    }
    memset(chunk, 0, size);
  }
  setup_line_clear(incoming);
  xSemaphoreGive(receiver_done);
  vTaskDelete(nullptr);
}

static ble_gatt_chr_def characteristics[] = {
    {.uuid = &command_uuid.u, .access_cb = access,
     .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC | BLE_GATT_CHR_F_WRITE_AUTHEN,
     .min_key_size = 16},
    {.uuid = &status_uuid.u, .access_cb = access,
     .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_NOTIFY | BLE_GATT_CHR_F_READ_ENC | BLE_GATT_CHR_F_READ_AUTHEN,
     .min_key_size = 16, .val_handle = &status_handle},
    {}};
static const ble_gatt_svc_def services[] = {
    {.type = BLE_GATT_SVC_TYPE_PRIMARY, .uuid = &service_uuid.u, .characteristics = characteristics},
    {}};

static void advertise();

static int gap_event(ble_gap_event* event, void*) {
  if (event->type == BLE_GAP_EVENT_CONNECT) {
    if (event->connect.status) {
      console_printf("slate.ble: connection failed %d\n", event->connect.status);
      advertise();
    } else {
      connection = event->connect.conn_handle;
      link_held.store(false);
      disconnected_at.store(0);
      console_line("slate.ble: connected");
      int result = ble_gap_security_initiate(connection);
      if (result && result != BLE_HS_EALREADY) console_printf("slate.ble: security start failed %d\n", result);
    }
  } else if (event->type == BLE_GAP_EVENT_DISCONNECT) {
    connection = BLE_HS_CONN_HANDLE_NONE;
    subscribed.store(false);
    disconnected_at.store(millis() | 1);
    generation.store((generation.load() + 1) & 0x7f);
#ifdef SLATE_TFT
    display_set_pairing(-1);
#else
    display_set_text("");
#endif
    console_line("slate.ble: disconnected");
    if (running.load()) advertise();
  } else if (event->type == BLE_GAP_EVENT_PASSKEY_ACTION) {
    if (event->passkey.params.action != BLE_SM_IOACT_DISP) return 0;
    ble_sm_io input{};
    input.action = BLE_SM_IOACT_DISP;
    input.passkey = esp_random() % 1000000;
    char text[32];
    snprintf(text, sizeof(text), "Pair code %06lu", static_cast<unsigned long>(input.passkey));
#ifdef SLATE_TFT
    display_set_pairing(int32_t(input.passkey));
#else
    display_set_text(text);
#endif
    console_printf("slate.ble: passkey %06lu\n", static_cast<unsigned long>(input.passkey));
    int result = ble_sm_inject_io(event->passkey.conn_handle, &input);
    if (result) console_printf("slate.ble: passkey failed %d\n", result);
  } else if (event->type == BLE_GAP_EVENT_ENC_CHANGE) {
    ble_gap_conn_desc descriptor{};
    int result = ble_gap_conn_find(event->enc_change.conn_handle, &descriptor);
    if (!event->enc_change.status && !result && descriptor.sec_state.encrypted &&
        descriptor.sec_state.authenticated) {
      console_line("slate.ble: paired");
#ifdef SLATE_TFT
      display_set_pairing(-1);
#else
      display_set_text("Paired");
#endif
    } else {
      console_printf("slate.ble: pairing failed %d\n", event->enc_change.status ? event->enc_change.status : result);
      ble_gap_terminate(event->enc_change.conn_handle, BLE_ERR_AUTH_FAIL);
    }
  } else if (event->type == BLE_GAP_EVENT_CONN_UPDATE) {
    ble_gap_conn_desc descriptor{};
    if (!event->conn_update.status && !ble_gap_conn_find(event->conn_update.conn_handle, &descriptor)) {
      Serial.printf("slate.ble: link interval %u ms, supervision timeout %u ms\n",
                    unsigned(descriptor.conn_itvl * 5 / 4), unsigned(descriptor.supervision_timeout * 10));
      link_held.store(descriptor.supervision_timeout >= SUPERVISION_TIMEOUT_10MS);
    } else {
      Serial.printf("slate.ble: link update failed %d\n", event->conn_update.status);
    }
  } else if (event->type == BLE_GAP_EVENT_SUBSCRIBE) {
    if (event->subscribe.attr_handle == status_handle) subscribed.store(event->subscribe.cur_notify);
  } else if (event->type == BLE_GAP_EVENT_ADV_COMPLETE && running.load()) {
    advertise();
  }
  return 0;
}

static void advertise() {
  if (!running.load()) return;
  ble_hs_adv_fields fields{};
  fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
  fields.name = reinterpret_cast<const uint8_t*>(name);
  fields.name_len = strlen(name);
  fields.name_is_complete = 1;
  int result = ble_gap_adv_set_fields(&fields);
  ble_hs_adv_fields response{};
  response.uuids128 = &service_uuid;
  response.num_uuids128 = 1;
  response.uuids128_is_complete = 1;
  if (!result) result = ble_gap_adv_rsp_set_fields(&response);
  ble_gap_adv_params parameters{};
  parameters.conn_mode = BLE_GAP_CONN_MODE_UND;
  parameters.disc_mode = BLE_GAP_DISC_MODE_GEN;
  if (!result) result = ble_gap_adv_start(address_type, nullptr, BLE_HS_FOREVER, &parameters, gap_event, nullptr);
  if (result) console_printf("slate.ble: advertising failed %d\n", result);
  else console_printf("slate.ble: advertising %s\n", name);
}

static void synchronized() {
  uint8_t address[6];
  int result = ble_hs_id_infer_auto(0, &address_type);
  if (!result) result = ble_hs_id_copy_addr(BLE_ADDR_PUBLIC, address, nullptr);
  if (result) {
    console_printf("slate.ble: address failed %d\n", result);
    return;
  }
  snprintf(name, sizeof(name), "Slate-%02X%02X", address[1], address[0]);
  ble_svc_gap_device_name_set(name);
  advertise();
}

static bool notify_ready(uint16_t handle) {
  ble_gap_conn_desc descriptor{};
  return running.load() && handle != BLE_HS_CONN_HANDLE_NONE && subscribed.load() &&
         !ble_gap_conn_find(handle, &descriptor) && descriptor.sec_state.encrypted &&
         descriptor.sec_state.authenticated;
}

static void send_task(void*) {
  uint8_t chunk[256];
  for (;;) {
    size_t size = 0;
    uint16_t handle = connection.load();
    uint16_t mtu = handle == BLE_HS_CONN_HANDLE_NONE ? 0 : ble_att_mtu(handle);
    size_t limit = mtu > 3 ? std::min<size_t>(mtu - 3, sizeof(chunk)) : 20;
    size = xStreamBufferReceive(outgoing, chunk, limit, portMAX_DELAY);
    if (!size) continue;
    sending.store(true);
    uint32_t started = millis();
    for (;;) {
      handle = connection.load();
      if (!notify_ready(handle)) break;
      os_mbuf* value = ble_hs_mbuf_from_flat(chunk, size);
      if (value && value->om_omp->omp_pool->mp_num_free < MSYS_RESERVE) {
        os_mbuf_free_chain(value);
        value = nullptr;
      }
      int result = value ? ble_gatts_notify_custom(handle, status_handle, value) : BLE_HS_ENOMEM;
      if (!result) break;
      if ((result != BLE_HS_ENOMEM && result != BLE_HS_EBUSY) || millis() - started > 10000) {
        Serial.printf("slate.ble: notify failed %d\n", result);
        break;
      }
      vTaskDelay(pdMS_TO_TICKS(10));
    }
    sending.store(false);
  }
}

static void host_task(void*) {
  nimble_port_run();
  nimble_port_freertos_deinit();
}

void ble_setup_boot(bool requested) {
  requested = requested || setup_request == 0x5a7e0001;
  setup_request = 0;
  if (requested) ble_setup_start();
  else release_controller();
}

void ble_setup_start(BleSetupCommandHandler handler) {
  if (running.load()) return;
  if (released) {
#ifdef SLATE_BRINGUP
    console_line("slate.ble: reset board before restarting BLE; controller memory was released");
    return;
#else
    console_line("slate.ble: restarting for setup");
    ble_setup_restart();
#endif
  }
  command_handler = handler;
  setup_line_clear(incoming);
  if (!outgoing) {
    outgoing = xStreamBufferCreate(OUTGOING_BYTES, 1);
    outgoing_lock = xSemaphoreCreateMutex();
    writes = xMessageBufferCreate(WRITES_BYTES);
    receiver_done = xSemaphoreCreateBinary();
    if (!outgoing || !outgoing_lock || !writes || !receiver_done ||
        xTaskCreate(send_task, "ble-setup-tx", 3072, nullptr, 3, &sender_handle) != pdPASS ||
        xTaskCreate(receive_task, "ble-setup-rx", 4096, nullptr, 3, &receiver_handle) != pdPASS) {
      Serial.println("slate.ble: reply stream allocation failed");
      return;
    }
  }
  esp_err_t result = nimble_port_init();
  if (result != ESP_OK) {
    console_printf("slate.ble: init failed %s\n", esp_err_to_name(result));
    return;
  }
  ble_hs_cfg.sync_cb = synchronized;
  ble_hs_cfg.sm_io_cap = BLE_HS_IO_DISPLAY_ONLY;
  ble_hs_cfg.sm_bonding = 0;
  ble_hs_cfg.sm_mitm = 1;
  ble_hs_cfg.sm_sc = 1;
  ble_hs_cfg.sm_sc_only = 1;
  ble_hs_cfg.sm_our_key_dist = 0;
  ble_hs_cfg.sm_their_key_dist = 0;
  ble_hs_cfg.store_status_cb = ble_store_util_status_rr;
  ble_svc_gap_init();
  ble_svc_gatt_init();
  int error = ble_att_set_preferred_mtu(256);
  if (!error) error = ble_gatts_count_cfg(services);
  if (!error) error = ble_gatts_add_svcs(services);
  if (error) {
    console_printf("slate.ble: services failed %d\n", error);
    nimble_port_deinit();
    release_controller();
    return;
  }
  running.store(true);
  ble_setup_status("ready");
  nimble_port_freertos_init(host_task);
}

bool ble_setup_active() { return running.load(); }

bool ble_setup_connected() {
  uint16_t handle = connection.load();
  ble_gap_conn_desc descriptor{};
  return running.load() && handle != BLE_HS_CONN_HANDLE_NONE && !ble_gap_conn_find(handle, &descriptor);
}

uint32_t ble_setup_disconnected_at() { return disconnected_at.load(); }

void ble_setup_name(char out[11]) {
  if (name[0]) {
    memcpy(out, name, sizeof(name));
    return;
  }
  uint8_t address[6] = {};
  esp_read_mac(address, ESP_MAC_BT);
  snprintf(out, 11, "Slate-%02X%02X", address[4], address[5]);
}

bool ble_setup_hold_link() {
  uint16_t handle = connection.load();
  if (!running.load() || handle == BLE_HS_CONN_HANDLE_NONE) return false;
  ble_gap_conn_desc descriptor{};
  if (!ble_gap_conn_find(handle, &descriptor) &&
      descriptor.supervision_timeout >= SUPERVISION_TIMEOUT_10MS) {
    return true;
  }
  ble_gap_upd_params parameters{};
  parameters.itvl_min = 24;
  parameters.itvl_max = 40;
  parameters.latency = 0;
  parameters.supervision_timeout = SUPERVISION_TIMEOUT_10MS;
  link_held.store(false);
  int result = ble_gap_update_params(handle, &parameters);
  if (result) {
    Serial.printf("slate.ble: link update request failed %d\n", result);
    return false;
  }
  uint32_t started = millis();
  while (!link_held.load() && millis() - started < 2000 && connection.load() == handle) {
    vTaskDelay(pdMS_TO_TICKS(10));
  }
  if (!link_held.load()) Serial.println("slate.ble: the phone did not confirm the 5 s link timeout");
  return link_held.load();
}

void ble_setup_report() {
  uint16_t handle = connection.load();
  ble_gap_conn_desc descriptor{};
  bool connected = running.load() && handle != BLE_HS_CONN_HANDLE_NONE &&
                   ble_gap_conn_find(handle, &descriptor) == 0;
  console_printf("slate.ble: active=%s connected=%s encrypted=%s authenticated=%s notify=%s restart_requires_reset=%s\n",
    running.load() ? "yes" : "no", connected ? "yes" : "no",
    connected && descriptor.sec_state.encrypted ? "yes" : "no",
    connected && descriptor.sec_state.authenticated ? "yes" : "no",
    subscribed.load() ? "yes" : "no", released ? "yes" : "no");
}

void ble_setup_status(const char* line) {
  Serial.printf("slate.setup: %s\n", line);
  portENTER_CRITICAL(&status_lock);
  strlcpy(status_line, line, sizeof(status_line));
  portEXIT_CRITICAL(&status_lock);
  if (!running.load() || !outgoing || !notify_ready(connection.load())) return;
  TickType_t wait = pdMS_TO_TICKS(3000);
  if (xSemaphoreTake(outgoing_lock, wait) != pdTRUE) {
    Serial.println("slate.ble: reply stream busy; a reply was not sent");
    return;
  }
  size_t length = strlen(line);
  size_t sent = xStreamBufferSend(outgoing, line, length, wait);
  if (sent == length) sent += xStreamBufferSend(outgoing, "\n", 1, wait);
  if (sent != length + 1) Serial.println("slate.ble: reply stream full; a reply was cut short");
  xSemaphoreGive(outgoing_lock);
}

static void drain_replies() {
  uint32_t started = millis();
  while (outgoing && (!xStreamBufferIsEmpty(outgoing) || sending.load()) &&
         millis() - started < 3000) {
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

void ble_setup_restart() {
  drain_replies();
  vTaskDelay(pdMS_TO_TICKS(100));
  setup_request = 0x5a7e0001;
  esp_restart();
}

void ble_setup_finish() {
  if (!running.load()) return;
  ble_setup_status("done");
  drain_replies();
  vTaskDelay(pdMS_TO_TICKS(20));
  running.store(false);
  console_line("slate.ble: setup done");
  int result = nimble_port_stop();
  if (result) {
    console_printf("slate.ble: stop failed %d\n", result);
    running.store(true);
    return;
  }
  esp_err_t error = nimble_port_deinit();
  if (error != ESP_OK) {
    console_printf("slate.ble: deinit failed %s\n", esp_err_to_name(error));
    return;
  }
  connection = BLE_HS_CONN_HANDLE_NONE;
  subscribed.store(false);
  uint8_t stop = STOP_RECEIVER;
  if (xMessageBufferSend(writes, &stop, 1, pdMS_TO_TICKS(5000)) != 1 ||
      xSemaphoreTake(receiver_done, pdMS_TO_TICKS(10000)) != pdTRUE) {
    Serial.println("slate.ble: setup receiver did not stop; deleting it");
    vTaskDelete(receiver_handle);
  }
  receiver_handle = nullptr;
  setup_line_clear(incoming);
  xSemaphoreTake(outgoing_lock, portMAX_DELAY);
  vTaskDelete(sender_handle);
  sender_handle = nullptr;
  vStreamBufferDelete(outgoing);
  outgoing = nullptr;
  vSemaphoreDelete(outgoing_lock);
  outgoing_lock = nullptr;
  vMessageBufferDelete(writes);
  writes = nullptr;
  vSemaphoreDelete(receiver_done);
  receiver_done = nullptr;
  release_controller();
#ifdef SLATE_TFT
  display_set_pairing(-1);
#else
  display_set_text("");
#endif
  console_line("slate.ble: stopped");
}
