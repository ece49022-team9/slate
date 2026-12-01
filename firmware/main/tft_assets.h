#pragma once
#include <stdint.h>

struct TftGlyph {
  uint32_t offset;
  uint8_t width;
  uint8_t height;
  int8_t x;
  int8_t y;
  uint16_t advance16;
};

struct TftFont {
  const TftGlyph* glyphs;
  const uint8_t* bits;
  uint8_t bpp;
  uint8_t ascent;
  uint8_t size;
};

struct TftMask {
  uint8_t width;
  uint8_t height;
  const uint8_t* bits;
};

struct TftLayer {
  TftMask mask;
  uint8_t role;
};

struct TftIcon {
  uint8_t width;
  uint8_t height;
  uint8_t count;
  const TftLayer* layers;
};

constexpr char TFT_DEGREE = 0x7f;
constexpr uint8_t TFT_FIRST_CHAR = 32;
constexpr uint8_t TFT_CHAR_COUNT = 96;

extern const TftFont TFT_FONT_STATUS;
extern const TftFont TFT_FONT_SMALL;
extern const TftFont TFT_FONT_LABEL;
extern const TftFont TFT_FONT_BODY;
extern const TftFont TFT_FONT_TITLE;
extern const TftFont TFT_FONT_BIG;
extern const TftFont TFT_FONT_HUGE;
extern const TftFont TFT_FONT_PIXEL;

extern const TftIcon TFT_ICON_WIFI_16;
extern const TftIcon TFT_ICON_WIFI_14;
extern const TftIcon TFT_ICON_MIC;
extern const TftIcon TFT_ICON_BATTERY;
extern const TftIcon TFT_ICON_BLUETOOTH;
extern const TftIcon TFT_ICON_CHECK_24;
extern const TftIcon TFT_ICON_X_24;
extern const TftIcon TFT_ICON_BANG_24;
extern const TftIcon TFT_ICON_CHECK_40;
extern const TftIcon TFT_ICON_X_40;
extern const TftIcon TFT_ICON_BANG_40;
extern const TftIcon TFT_ICON_WIFI_OFF_24;
extern const TftIcon TFT_ICON_WIFI_OFF_40;
extern const TftIcon TFT_ICON_CHECK_14;
extern const TftIcon TFT_ICON_WEATHER_CLEAR_48;
extern const TftIcon TFT_ICON_WEATHER_PARTLY_CLOUDY_48;
extern const TftIcon TFT_ICON_WEATHER_CLOUDY_48;
extern const TftIcon TFT_ICON_WEATHER_RAIN_48;
extern const TftIcon TFT_ICON_WEATHER_SNOW_48;
extern const TftIcon TFT_ICON_WEATHER_STORM_48;
extern const TftIcon TFT_ICON_WEATHER_FOG_48;
extern const TftIcon TFT_ICON_WEATHER_NIGHT_48;
extern const TftIcon TFT_ICON_WEATHER_CLEAR_32;
extern const TftIcon TFT_ICON_WEATHER_PARTLY_CLOUDY_32;
extern const TftIcon TFT_ICON_WEATHER_CLOUDY_32;
extern const TftIcon TFT_ICON_WEATHER_RAIN_32;
extern const TftIcon TFT_ICON_WEATHER_SNOW_32;
extern const TftIcon TFT_ICON_WEATHER_STORM_32;
extern const TftIcon TFT_ICON_WEATHER_FOG_32;
extern const TftIcon TFT_ICON_WEATHER_NIGHT_32;
extern const TftIcon* const TFT_WEATHER_48[8];
extern const TftIcon* const TFT_WEATHER_32[8];
constexpr uint8_t TFT_WEATHER_KINDS = 8;
constexpr uint8_t TFT_WEATHER_CUT_ROLE = 7;
extern const uint16_t TFT_ATAN16[257];
extern const float TFT_BREATH[120];
