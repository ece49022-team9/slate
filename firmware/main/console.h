#pragma once
#include <stddef.h>

class String;

void console_write(const void* data, size_t size);
void console_printf(const char* format, ...) __attribute__((format(printf, 1, 2)));
void console_line(const char* text);
void console_line(const String& text);
