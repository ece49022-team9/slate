#pragma once

class LteFallback {
  bool attempted = false;

 public:
  bool due(bool online, bool eligible, unsigned long down_ms, unsigned long wait_ms) {
    if (online) attempted = false;
    if (online || !eligible || attempted || down_ms < wait_ms) return false;
    attempted = true;
    return true;
  }
};
