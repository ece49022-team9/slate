#include <Arduino.h>
#include <Wire.h>
#include "Adafruit_DRV2605.h"
#include "board.h"
#include "haptics.h"
#include "cloud.h"

uint32_t fake_now = 1000;
std::array<int, 64> fake_levels;
FakeSerial Serial;
TwoWire Wire;
FakeDrv fake_drv;
static SlateState state = IDLE;
static bool live = false;
SlateState slate_get_state() { return state; }
bool cloud_live() { return live; }

using Played = std::vector<uint8_t>;
static void tick(uint32_t ms = 20, bool audio = false) { fake_now += ms; haptics_update(audio); }
static void enter(SlateState s) { state = s; haptics_set_state(s); }

int main(int argc, char** argv) {
  assert(argc == 2);
  std::string test = argv[1];
  if (test == "missing") {
    fake_drv.present = false;
    haptics_start();
    assert(fake_levels[HAPTICS_EN] == LOW);
    assert(!haptics_request(1));
    enter(SLATE_MUTE); tick();
    assert(fake_drv.played.empty());
    return 0;
  }
  haptics_start();
  assert(Wire.sda == HAPTICS_SDA && Wire.scl == HAPTICS_SCL);
  assert(fake_levels[HAPTICS_EN] == HIGH && fake_drv.erm && fake_drv.library == 1);
  if (test == "idle-cues") {
    enter(SLATE_MUTE); tick();
    enter(SLATE_ERROR); tick();
    enter(IDLE); tick();
    assert(haptics_request(1)); tick();
    assert((fake_drv.played == Played{10, 14, 1}));
  } else if (test == "conversation-silent") {
    for (SlateState s : {SLATE_LISTEN, SLATE_TRANSCRIBE, SLATE_RESPOND}) {
      enter(s);
      assert(!haptics_request(1));
      tick(); tick(1000);
    }
    assert(fake_drv.played.empty());
  } else if (test == "live-call") {
    live = true;
    assert(!haptics_request(1));
    enter(SLATE_MUTE); tick(); tick(1000);
    assert(fake_drv.played.empty());
    live = false;
    tick(); tick(HAPTICS_QUIET_TAIL_MS);
    assert(fake_drv.played.empty());  // Cue during the call was dropped, not replayed.
  } else if (test == "stops-mid-effect") {
    enter(SLATE_ERROR); tick();
    assert((fake_drv.played == Played{14}));
    enter(SLATE_LISTEN); tick();
    assert(fake_drv.stops == 1);
    tick();
    assert(fake_drv.stops == 1);  // Only stops what is playing.
  } else if (test == "quiet-tail") {
    enter(SLATE_RESPOND); tick();
    enter(SLATE_ERROR); tick();
    assert(fake_drv.played.empty());  // Speaker may still be draining.
    tick(HAPTICS_QUIET_TAIL_MS - 40);
    assert(fake_drv.played.empty());
    tick(40);
    assert((fake_drv.played == Played{14}));
  } else if (test == "tail-then-conversation") {
    enter(SLATE_LISTEN); tick();
    enter(SLATE_MUTE); tick();
    enter(SLATE_LISTEN); tick();
    enter(IDLE); tick(); tick(HAPTICS_QUIET_TAIL_MS);
    assert(fake_drv.played.empty());
  } else if (test == "speaker-test") {
    assert(haptics_request(1));
    tick(20, true); tick(HAPTICS_QUIET_TAIL_MS, true);
    tick(); tick(HAPTICS_QUIET_TAIL_MS);
    assert(fake_drv.played.empty());
  } else if (test == "shutdown") {
    haptics_stop();
    assert(fake_drv.standby && fake_levels[HAPTICS_EN] == LOW);
    assert(!haptics_request(1));
    enter(SLATE_MUTE); tick();
    assert(fake_drv.played.empty());
  } else {
    return 2;
  }
  return 0;
}
