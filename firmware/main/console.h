#pragma once
#include <stddef.h>
#include <stdint.h>

class String;

void console_write(const void* data, size_t size);
size_t console_write_whole(const void* data, size_t size, uint32_t stall_ms);
void console_printf(const char* format, ...) __attribute__((format(printf, 1, 2)));
void console_line(const char* text);
void console_line(const String& text);
