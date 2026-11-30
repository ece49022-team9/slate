#pragma once
#include <stdint.h>

enum class CardKind : uint8_t { NONE, ANSWER, WEATHER, LIST, TIMER, TASK, CONFIRM };
enum class Sky : uint8_t { CLEAR, PARTLY_CLOUDY, CLOUDY, RAIN, SNOW, STORM, FOG, NIGHT };
enum class Tone : uint8_t { INFO, OK, WARN };
enum class StepState : uint8_t { DONE, ACTIVE, TODO };

struct CardAnswer {
  char label[25];
  char value[11];
  char sub[25];
  char title[49];
  char source[33];
};

struct CardHour {
  char at[5];
  Sky sky;
  int16_t temp;
};

struct CardWeather {
  char place[25];
  int16_t temp;
  Sky sky;
  char text[25];
  int16_t high;
  int16_t low;
  uint8_t hours;
  CardHour hour[4];
};

struct CardItem {
  char lead[9];
  char title[29];
  char sub[29];
  Tone tone;
};

struct CardList {
  char label[25];
  uint8_t count;
  CardItem items[3];
};

struct CardTimer {
  char label[21];
  uint32_t total_s;
  uint32_t remaining_s;
  char rings_at[9];
};

struct CardStep {
  char text[29];
  StepState state;
};

struct CardTask {
  char task_id[33];
  char title[33];
  uint8_t count;
  CardStep steps[3];
  char since[9];
};

struct CardConfirm {
  char action[25];
  char to[25];
  char body[97];
  uint16_t expires_in_s;
};

struct DisplayCard {
  CardKind kind;
  uint16_t ttl_s;
  union {
    CardAnswer answer;
    CardWeather weather;
    CardList list;
    CardTimer timer;
    CardTask task;
    CardConfirm confirm;
  };
};

struct DisplayOutcomeText {
  char label[25];
  char title[41];
  char detail[97];
  char footer[33];
  bool verified;
};

struct DisplayGlance {
  bool weather;
  int16_t temp;
  Sky sky;
  char text[25];
  bool next;
  char at[9];
  char title[33];
};

struct DisplayExtras {
  char live[65];
  char asked[65];
  DisplayOutcomeText outcome;
  DisplayCard card;
  unsigned card_revision;
  uint64_t card_ms;
  bool timer;
  CardTimer timer_card;
  uint64_t timer_ms;
  uint8_t tasks;
  uint64_t tasks_ms;
  uint32_t tasks_ttl_s;
  bool glance;
  DisplayGlance glance_card;
  uint64_t glance_ms;
  uint32_t glance_ttl_s;
};

uint64_t display_ms();
void display_pin_ms(int64_t ms);

void display_extras(DisplayExtras& out, unsigned& revision);
unsigned display_extras_revision();
void display_set_live(const char* text);
void display_set_asked(const char* text);
void display_set_outcome_text(const DisplayOutcomeText& text);
void display_set_card(const DisplayCard& card);
void display_clear_card();
void display_cancel_timer();
void display_set_tasks(uint8_t count);
void display_set_glance(const DisplayGlance& glance, uint32_t ttl_s);
