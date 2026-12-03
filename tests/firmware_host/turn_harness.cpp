#include <stdio.h>
#include <stdlib.h>
#include "turn_machine.h"

int main() {
  TurnMachine machine;
  char kind;
  while (scanf(" %c", &kind) == 1) {
    unsigned long now;
    TurnOutput out;
    if (kind == 'e') {
      unsigned event;
      if (scanf("%u %lu", &event, &now) != 2) return 2;
      out = machine.event(TurnEvent(event), uint32_t(now));
    } else if (kind == 'a') {
      float level;
      if (scanf("%f %lu", &level, &now) != 2) return 2;
      out = machine.audio(level, uint32_t(now));
    } else if (kind == 't') {
      if (scanf("%lu", &now) != 1) return 2;
      out = machine.tick(uint32_t(now));
    } else if (kind == 'f') {
      unsigned state;
      if (scanf("%u %lu", &state, &now) != 2) return 2;
      out = machine.force(TurnState(state), uint32_t(now));
    } else if (kind == 'b') {
      static ButtonGesture gesture;
      unsigned pressed;
      if (scanf("%u %lu", &pressed, &now) != 2) return 2;
      TurnEvent event;
      if (gesture.step(pressed != 0, uint32_t(now), event)) printf("button %u\n", unsigned(event));
      else printf("button none\n");
      fflush(stdout);
      continue;
    } else if (kind == 'q') {
      return 0;
    } else {
      return 2;
    }
    printf("%u %u %u %u %d %d %d %d %d %d %d %.9g\n", unsigned(out.from), unsigned(out.to),
           unsigned(out.actions), unsigned(out.origin), machine.muted(), machine.online(),
           machine.approval_pending(), machine.heard_speech(), machine.wake_armed(), machine.held(), machine.answer_window(),
           double(machine.floor_db()));
    fflush(stdout);
  }
  return 0;
}
