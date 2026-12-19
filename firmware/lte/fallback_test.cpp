#include <cassert>
#include <climits>
#include "lte_fallback.h"

int main() {
  LteFallback fallback;
  assert(!fallback.due(true, true, 60000, 30000));
  assert(!fallback.due(false, true, 29999, 30000));
  assert(!fallback.due(false, false, 30000, 30000));
  assert(fallback.due(false, true, 30000, 30000));
  assert(!fallback.due(false, true, 120000, 30000));
  assert(!fallback.due(true, false, 0, 30000));
  unsigned long last = ULONG_MAX - 29999;
  assert(fallback.due(false, true, 0UL - last, 30000));
}
