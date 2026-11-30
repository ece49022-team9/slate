#include <Arduino.h>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "console.h"

static SemaphoreHandle_t console_lock() {
  static SemaphoreHandle_t lock = xSemaphoreCreateMutex();
  return lock;
}

void console_write(const void* data, size_t size) {
  if (!size) return;
  SemaphoreHandle_t lock = console_lock();
  if (lock) xSemaphoreTake(lock, portMAX_DELAY);
  Serial.write(static_cast<const uint8_t*>(data), size);
  if (lock) xSemaphoreGive(lock);
}

size_t console_write_whole(const void* data, size_t size, uint32_t stall_ms) {
  const uint8_t* bytes = static_cast<const uint8_t*>(data);
  SemaphoreHandle_t lock = console_lock();
  if (lock) xSemaphoreTake(lock, portMAX_DELAY);
  size_t sent = 0;
  uint32_t progress_at = millis();
  while (sent < size) {
    int room = Serial.availableForWrite();
    size_t chunk = room > 0 ? size - sent < size_t(room) ? size - sent : size_t(room) : 0;
    size_t wrote = chunk ? Serial.write(bytes + sent, chunk) : 0;
    if (wrote) {
      sent += wrote;
      progress_at = millis();
    } else if (millis() - progress_at >= stall_ms) {
      break;
    } else {
      vTaskDelay(1);
    }
  }
  if (lock) xSemaphoreGive(lock);
  return sent;
}

static void write_formatted(const char* format, va_list args) {
  char local[256];
  va_list copy;
  va_copy(copy, args);
  int size = vsnprintf(local, sizeof(local), format, args);
  if (size < 0) {
    va_end(copy);
    return;
  }
  if (size_t(size) < sizeof(local)) {
    console_write(local, size);
    va_end(copy);
    return;
  }
  char* line = static_cast<char*>(malloc(size + 1));
  if (line) {
    vsnprintf(line, size + 1, format, copy);
    console_write(line, size);
    free(line);
  } else {
    local[sizeof(local) - 3] = '\r';
    local[sizeof(local) - 2] = '\n';
    console_write(local, sizeof(local) - 1);
  }
  va_end(copy);
}

void console_printf(const char* format, ...) {
  va_list args;
  va_start(args, format);
  write_formatted(format, args);
  va_end(args);
}

void console_line(const char* text) { console_printf("%s\r\n", text); }

void console_line(const String& text) { console_line(text.c_str()); }
