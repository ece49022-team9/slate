#pragma once
#include <stddef.h>

bool ethernet_start();
void ethernet_stop();
bool ethernet_address(char* out, size_t capacity);
