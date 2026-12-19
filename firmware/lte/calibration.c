#include "board_xtal.h"
#include <stdbool.h>

static int32_t correction;
static bool measured;

int board_xtal_load(int32_t *ppb) {
    if (!measured) return -1;
    *ppb = correction;
    return 0;
}

int board_xtal_store(int32_t ppb) {
    measured = true;
    correction = ppb;
    return 0;
}

int board_xtal_clear(void) {
    measured = false;
    return 0;
}
