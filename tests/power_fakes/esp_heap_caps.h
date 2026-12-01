#pragma once
#include <stddef.h>
#include <stdlib.h>

#define MALLOC_CAP_SPIRAM (1 << 10)
#define MALLOC_CAP_8BIT (1 << 2)

inline void* heap_caps_malloc(size_t size, unsigned) { return malloc(size); }
