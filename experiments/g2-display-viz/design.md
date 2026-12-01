# G2: charts, scores, pictures and pixel art on Slate's screen

Branch feat/display-viz (based on overnight/new-display plus feat/weather-card).

## Decision: draw data on the board, send pictures as palette bitmaps

Measured on the 224x184 card under the header (the same card every other card uses):

| Screen | Card JSON on the wire | Same card rendered on the server, zlib RGB565 | Raw RGB565 |
|---|---|---|---|
| Apple, past week (area chart) | 625 B | 4,544 B | 82,432 B |
| S&P 500 today (line chart, previous close) | 604 B | 4,303 B | 82,432 B |
| Bitcoin tile with sparkline | 438 B | 5,537 B | 82,432 B |
| 3 stock watchlist with sparklines | 793 B | 4,523 B | 82,432 B |
| Scoreboard with scorers | 599 B | 5,150 B | 82,432 B |
| League table, 6 rows | 493 B | 4,945 B | 82,432 B |
| 16x16 pixel cat (palette bitmap) | 439 B | 1,659 B | 82,432 B |

Existing cards (weather, list, answer) cost 150 to 300 B as JSON versus 4.2 to 4.8 KB as server-rendered patches. The speaking orb animates on the board; streamed change-only patches (the Muse model) cost about 1.4 KB per orb frame, 42 KB/s at 30 fps, so local animation stays on the board.

Photos are different: there is no structure to send, so they are pixels whichever way. A 224x168 photo:

| Encoding | 5 sample photos |
|---|---|
| zlib RGB565 (Muse patches) | 24 to 52 KB |
| 256-color palette, dithered, zlib | 17 to 35 KB |
| 64-color palette, dithered, zlib | 9 to 24 KB |
| JPEG q70 | 4 to 9 KB |

Chosen: a palette bitmap (up to 256 colors, one byte per pixel, zlib) for photos, album art, maps and pixel art, stepped down from 256 colors until it fits 24 KB, hard cap 32 KB. JPEG is 2.5 to 3 times smaller but its decoder on the S3 (ROM TJpgDec) and Pillow's libjpeg do not give the same pixels, so the Python reference could not stay pixel exact; the ROM inflater (tinfl) and Python's zlib do. One decoder serves photos and pixel art. 20 to 24 KB is 5 to 6 frames of 4 KB, about 0.2 s on Wi-Fi.

Board cost: plot, shade and bitmap items are all-integer; a chart is about 27k column steps plus 18k pixel blends, a full photo 41k palette lookups, a few ms at 240 MHz, before the same SPI push every card already pays (82 KB card region, about 16 ms at 40 MHz). Inflate of a 41 KB picture is a few ms in ROM. Memory: three 41.7 KB picture slots, a 32 KB assembly buffer and the 11 KB inflater in PSRAM, allocated on first picture. Static RAM of the S3 TFT image: 19.1%, flash 30.2%.

## Protocol (additive; requirement 14's three commands are unchanged)
- hello gains "cards": 2 on TFT images. The server sends chart, stat, score, table, image cards and bitmap frames only to a device that announced it; others get nothing new and the tool tells the agent the screen can't show it.
- New card kinds, same {"type":"card","turn_id","kind","ttl_s","data"} shape, up to 4 KB per frame (old kinds keep 1 KB): chart (line, area, bar; 1 to 2 series of 2 to 120 points scaled 0 to 1000, or 1 to 24 bars; up to 4 y ticks and 6 x ticks; base line; value, change, tone, icon, source), stat (big value, change, sub, sparkline of up to 48 points), score (league, status, live, two sides with name, abbr, score, #RRGGBB color, up to 6 goals and red cards, note, source), table (1 to 4 columns, 1 to 6 rows of cells, per row tone, color dot, mark, sparkline of up to 32 points), image (layout photo or art, title, caption, source, bitmap {id, w<=224, h<=184, frames<=8, fps, scale<=8, colors<=256, bytes<=32768, crc32, clear}). w*h*frames <= 41,216 and the scaled size must fit the card.
- {"type":"bitmap","turn_id","id","index","count","data": base64 of at most 4096 bytes}, at most 8 per picture, frame at most 6 KB, sent before its image card on the same turn or live call. The board checks order, size, CRC, that it inflates to exactly palette plus pixels, and that no pixel names a color past the palette; anything else is logged and dropped.
- Shared vectors: tests/vectors/display_cards.json gained 63 visual cases; slate.screen.cards.verdict() and the board parser agree on all of them and on fuzzed messages.
- Icons: 48 Material Icons (Apache-2.0) baked at 16 and 32 px, named in the "icon" field.

## Agent tools (slate-device MCP)
show_stock, show_stocks, show_score, show_scores, show_standings, show_chart (only numbers from a tool or the user, with a source), show_pixel_art, show_picture (Commons photo, Apple Music album art, street map, or a public image link; private addresses refused). Data: Yahoo Finance with Nasdaq, CNBC and CoinGecko fallbacks (keyless), ESPN's keyless site API for soccer and US sports, Wikimedia Commons, iTunes Search, CARTO dark tiles over OpenStreetMap.
