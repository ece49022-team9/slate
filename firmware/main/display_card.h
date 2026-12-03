#pragma once
#include <stdint.h>

enum class CardKind : uint8_t {
  NONE, ANSWER, WEATHER, LIST, TIMER, TASK, CONFIRM, CHART, STAT, SCORE, TABLE, IMAGE
};
enum class VizTone : uint8_t { UP, DOWN, FLAT, INFO, ACCENT };
enum class ChartStyle : uint8_t { LINE, AREA, BAR };
enum class Side : uint8_t { HOME, AWAY };
enum class EventKind : uint8_t { GOAL, PENALTY, OWN_GOAL, RED_CARD };
enum class ImageLayout : uint8_t { PHOTO, ART };

constexpr uint8_t ICON_NONE = 0xFF;
constexpr unsigned CHART_POINTS = 120;
constexpr unsigned CHART_SERIES = 2;
constexpr unsigned STAT_POINTS = 48;
constexpr unsigned ROW_POINTS = 32;
constexpr unsigned TABLE_COLUMNS = 4;
constexpr unsigned TABLE_ROWS = 6;
constexpr unsigned SCORE_EVENTS = 6;
constexpr int IMAGE_W = 224;
constexpr int IMAGE_H = 184;
constexpr unsigned IMAGE_PIXELS = unsigned(IMAGE_W) * IMAGE_H;
constexpr unsigned IMAGE_BYTES = 32768;
constexpr unsigned IMAGE_FRAMES = 8;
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

struct CardSeries {
  uint8_t count;
  bool toned;
  VizTone tone;
  uint16_t points[CHART_POINTS];
};

struct CardTick {
  uint16_t at;
  char text[9];
};

struct CardChart {
  char label[25];
  char value[13];
  char change[21];
  VizTone tone;
  uint8_t icon;
  ChartStyle style;
  uint8_t series_count;
  CardSeries series[CHART_SERIES];
  int16_t highlight;
  int16_t base;
  uint8_t y_count;
  CardTick y[4];
  uint8_t x_count;
  CardTick x[6];
  char source[33];
};

struct CardStat {
  char label[25];
  char value[13];
  char change[21];
  VizTone tone;
  uint8_t icon;
  char sub[33];
  uint8_t spark_count;
  uint16_t spark[STAT_POINTS];
  char source[33];
};

struct CardSide {
  char name[15];
  char abbr[5];
  int16_t score;
  bool colored;
  uint16_t color;
};

struct CardEvent {
  Side side;
  EventKind kind;
  char text[21];
};

struct CardScore {
  char league[25];
  uint8_t icon;
  char status[13];
  bool live;
  CardSide home;
  CardSide away;
  uint8_t event_count;
  CardEvent events[SCORE_EVENTS];
  char note[33];
  char source[33];
};

struct CardColumn {
  char text[11];
  bool left;
};

struct CardRow {
  char cells[TABLE_COLUMNS][17];
  bool toned;
  VizTone tone;
  bool colored;
  uint16_t color;
  bool mark;
  uint8_t spark_count;
  uint16_t spark[ROW_POINTS];
};

struct CardTable {
  char label[25];
  uint8_t icon;
  uint8_t column_count;
  CardColumn columns[TABLE_COLUMNS];
  uint8_t row_count;
  CardRow rows[TABLE_ROWS];
  char source[33];
};

struct CardImage {
  ImageLayout layout;
  char title[25];
  char caption[49];
  char source[33];
  char id[17];
  uint16_t w;
  uint16_t h;
  uint8_t frames;
  uint8_t fps;
  uint8_t scale;
  uint16_t colors;
  uint16_t bytes;
  uint32_t crc;
  int16_t clear;
  uint8_t slot;
  uint32_t generation;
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
    CardChart chart;
    CardStat stat;
    CardScore score;
    CardTable table;
    CardImage image;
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
