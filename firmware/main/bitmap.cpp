#include "bitmap.h"
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#if __has_include(<miniz.h>)
#include <miniz.h>
#define SLATE_ROM_INFLATE 1
#else
#include <zlib.h>
#endif
#if __has_include("esp_heap_caps.h")
#include "esp_heap_caps.h"
#define SLATE_BITMAP_PSRAM 1
#endif

namespace {

constexpr size_t SLOT_BYTES = 512 + IMAGE_PIXELS;

struct Slot {
  std::atomic<uint32_t> generation;
  uint16_t w;
  uint16_t h;
  uint16_t colors;
  uint8_t frames;
  uint8_t* bytes;
};

struct Store {
  std::mutex lock;
  uint8_t* assembly;
  size_t used;
  char id[17];
  uint8_t next;
  uint8_t count;
  bool complete;
  Slot slots[BITMAP_SLOTS];
  std::atomic<int> held;
  int latest;
  uint32_t generations;
#ifdef SLATE_ROM_INFLATE
  tinfl_decompressor* inflater;
#endif
  bool ready;
  bool failed;
};

void* big(size_t size) {
#ifdef SLATE_BITMAP_PSRAM
  return heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
#else
  return std::malloc(size);
#endif
}

void release(void*& memory) {
  std::free(memory);
  memory = nullptr;
}

Store& store() {
  static Store* shared = [] {
    Store* s = new Store();
    s->held.store(-1);
    s->latest = -1;
    return s;
  }();
  return *shared;
}

bool prepare(Store& s) {
  if (s.ready) return true;
  if (s.failed) return false;
  void* assembly = big(IMAGE_BYTES);
  void* slots[BITMAP_SLOTS];
  bool ok = assembly != nullptr;
  for (unsigned i = 0; i < BITMAP_SLOTS; ++i) {
    slots[i] = big(SLOT_BYTES);
    ok = ok && slots[i];
  }
#ifdef SLATE_ROM_INFLATE
  void* inflater = big(sizeof(tinfl_decompressor));
  ok = ok && inflater;
#endif
  if (!ok) {
    release(assembly);
    for (void*& slot : slots) release(slot);
#ifdef SLATE_ROM_INFLATE
    release(inflater);
#endif
    s.failed = true;
    return false;
  }
  s.assembly = static_cast<uint8_t*>(assembly);
  for (unsigned i = 0; i < BITMAP_SLOTS; ++i) s.slots[i].bytes = static_cast<uint8_t*>(slots[i]);
#ifdef SLATE_ROM_INFLATE
  s.inflater = static_cast<tinfl_decompressor*>(inflater);
#endif
  s.ready = true;
  return true;
}

bool fail(char* why, size_t size, const char* text) {
  std::snprintf(why, size, "%s", text);
  return false;
}

int sextet(char ch) {
  if (ch >= 'A' && ch <= 'Z') return ch - 'A';
  if (ch >= 'a' && ch <= 'z') return ch - 'a' + 26;
  if (ch >= '0' && ch <= '9') return ch - '0' + 52;
  if (ch == '+') return 62;
  if (ch == '/') return 63;
  return -1;
}

bool base64(const char* text, size_t length, uint8_t* out, size_t limit, uint16_t& size) {
  if (!length || length % 4) return false;
  size_t pad = 0;
  if (text[length - 1] == '=') ++pad;
  if (length >= 2 && text[length - 2] == '=') ++pad;
  if (pad == 2 && text[length - 1] != '=') return false;
  size_t produced = length / 4 * 3 - pad;
  if (produced > limit) return false;
  size_t used = 0;
  for (size_t i = 0; i < length; i += 4) {
    int v[4];
    for (int k = 0; k < 4; ++k) {
      char ch = text[i + k];
      if (ch == '=' && i + k >= length - pad) v[k] = 0;
      else if ((v[k] = sextet(ch)) < 0) return false;
    }
    uint32_t group = (uint32_t(v[0]) << 18) | (uint32_t(v[1]) << 12) | (uint32_t(v[2]) << 6) | uint32_t(v[3]);
    uint8_t three[3] = {uint8_t(group >> 16), uint8_t(group >> 8), uint8_t(group)};
    for (int k = 0; k < 3 && used < produced; ++k) out[used++] = three[k];
  }
  size = uint16_t(used);
  return true;
}

bool valid_id(const char* id, size_t size) {
  if (!size || size > 16) return false;
  for (size_t i = 0; i < size; ++i) {
    char ch = id[i];
    bool ok = (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') ||
              ch == '_' || ch == '-';
    if (!ok) return false;
  }
  return true;
}

bool inflate(Store& s, const uint8_t* source, size_t size, uint8_t* out, size_t expected) {
#ifdef SLATE_ROM_INFLATE
  tinfl_init(s.inflater);
  size_t in = size, made = expected;
  tinfl_status status = tinfl_decompress(s.inflater, source, &in, out, out, &made,
                                         TINFL_FLAG_PARSE_ZLIB_HEADER |
                                             TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF);
  return status == TINFL_STATUS_DONE && made == expected;
#else
  (void)s;
  z_stream z{};
  if (inflateInit(&z) != Z_OK) return false;
  z.next_in = const_cast<uint8_t*>(source);
  z.avail_in = uInt(size);
  z.next_out = out;
  z.avail_out = uInt(expected);
  int result = ::inflate(&z, Z_FINISH);
  size_t made = z.total_out;
  inflateEnd(&z);
  return result == Z_STREAM_END && made == expected;
#endif
}

}

uint32_t bitmap_crc32(const uint8_t* data, size_t size) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < size; ++i) {
    crc ^= data[i];
    for (int k = 0; k < 8; ++k) crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
  }
  return ~crc;
}

bool bitmap_chunk_parse(JsonVariantConst message, BitmapChunk& chunk, char* why, size_t why_size) {
  why[0] = 0;
  JsonVariantConst id = message["id"];
  if (!id.is<const char*>()) return fail(why, why_size, "id is not a valid id");
  JsonString given = id.as<JsonString>();
  if (given.size() != std::strlen(given.c_str()) || !valid_id(given.c_str(), given.size())) {
    return fail(why, why_size, "id is not a valid id");
  }
  std::memcpy(chunk.id, given.c_str(), given.size());
  chunk.id[given.size()] = 0;
  JsonVariantConst count = message["count"], index = message["index"];
  if (count.isNull()) return fail(why, why_size, "count is missing");
  if (!count.is<int32_t>() || count.is<bool>()) return fail(why, why_size, "count is not an integer");
  if (count.as<int32_t>() < 1 || count.as<int32_t>() > int32_t(BITMAP_CHUNKS)) {
    return fail(why, why_size, "count is out of range");
  }
  if (index.isNull()) return fail(why, why_size, "index is missing");
  if (!index.is<int32_t>() || index.is<bool>()) return fail(why, why_size, "index is not an integer");
  if (index.as<int32_t>() < 0 || index.as<int32_t>() > int32_t(BITMAP_CHUNKS) - 1) {
    return fail(why, why_size, "index is out of range");
  }
  chunk.count = uint8_t(count.as<int32_t>());
  chunk.index = uint8_t(index.as<int32_t>());
  if (chunk.index >= chunk.count) return fail(why, why_size, "index is not below count");
  JsonVariantConst data = message["data"];
  if (!data.is<const char*>()) return fail(why, why_size, "data is not a string");
  JsonString text = data.as<JsonString>();
  if (!text.size()) return fail(why, why_size, "data is not a string");
  if (text.size() > 4 * BITMAP_CHUNK / 3 + 4) return fail(why, why_size, "data is too long");
  if (text.size() != std::strlen(text.c_str())) return fail(why, why_size, "data is not base64");
  if (!base64(text.c_str(), text.size(), chunk.bytes, BITMAP_CHUNK, chunk.size)) {
    return fail(why, why_size, "data is not base64");
  }
  if (!chunk.size) return fail(why, why_size, "data is too long");
  return true;
}

bool bitmap_add(const BitmapChunk& chunk, char* why, size_t why_size) {
  Store& s = store();
  std::lock_guard<std::mutex> hold(s.lock);
  if (!prepare(s)) return fail(why, why_size, "no memory for pictures");
  if (chunk.index == 0) {
    s.used = 0;
    s.next = 0;
    s.complete = false;
    s.count = chunk.count;
    std::strcpy(s.id, chunk.id);
  }
  if (chunk.index != s.next || chunk.count != s.count || std::strcmp(chunk.id, s.id)) {
    s.used = 0;
    s.next = 0;
    s.complete = false;
    s.id[0] = 0;
    return fail(why, why_size, "chunk is out of order");
  }
  if (s.used + chunk.size > IMAGE_BYTES) {
    s.id[0] = 0;
    s.used = 0;
    s.next = 0;
    return fail(why, why_size, "picture is over 32 KB");
  }
  std::memcpy(s.assembly + s.used, chunk.bytes, chunk.size);
  s.used += chunk.size;
  s.next = uint8_t(chunk.index + 1);
  s.complete = s.next == s.count;
  return true;
}

void bitmap_reset() {
  Store& s = store();
  std::lock_guard<std::mutex> hold(s.lock);
  s.used = 0;
  s.next = 0;
  s.complete = false;
  s.id[0] = 0;
}

bool bitmap_attach(CardImage& image, char* why, size_t why_size) {
  Store& s = store();
  std::lock_guard<std::mutex> hold(s.lock);
  if (!prepare(s)) return fail(why, why_size, "no memory for pictures");
  if (!s.complete || std::strcmp(s.id, image.id)) return fail(why, why_size, "its picture never arrived");
  s.complete = false;
  s.id[0] = 0;
  if (s.used != image.bytes) return fail(why, why_size, "its picture has the wrong size");
  if (bitmap_crc32(s.assembly, s.used) != image.crc) return fail(why, why_size, "its picture fails its checksum");
  const size_t pixels = size_t(image.w) * image.h * image.frames;
  const size_t expected = size_t(image.colors) * 2 + pixels;
  if (pixels > IMAGE_PIXELS || expected > SLOT_BYTES) return fail(why, why_size, "its picture is too big");
  int chosen = -1;
  for (int i = 0; i < int(BITMAP_SLOTS) && chosen < 0; ++i) {
    if (i == s.latest) continue;
    uint32_t before = s.slots[i].generation.exchange(0, std::memory_order_seq_cst);
    if (s.held.load(std::memory_order_seq_cst) == i) {
      s.slots[i].generation.store(before, std::memory_order_seq_cst);
      continue;
    }
    chosen = i;
  }
  if (chosen < 0) return fail(why, why_size, "every picture slot is busy");
  Slot& slot = s.slots[chosen];
  if (!inflate(s, s.assembly, s.used, slot.bytes, expected)) {
    return fail(why, why_size, "its picture does not inflate to its size");
  }
  const uint8_t* indices = slot.bytes + size_t(image.colors) * 2;
  for (size_t i = 0; i < pixels; ++i) {
    if (indices[i] >= image.colors) return fail(why, why_size, "its picture uses a color it does not list");
  }
  slot.w = image.w;
  slot.h = image.h;
  slot.colors = image.colors;
  slot.frames = image.frames;
  uint32_t generation = ++s.generations;
  if (!generation) generation = ++s.generations;
  slot.generation.store(generation, std::memory_order_seq_cst);
  s.latest = chosen;
  image.slot = uint8_t(chosen);
  image.generation = generation;
  return true;
}

void bitmap_hold(int slot) { store().held.store(slot, std::memory_order_seq_cst); }

bool bitmap_view(uint8_t slot, uint32_t generation, BitmapView& view) {
  if (slot >= BITMAP_SLOTS || !generation) return false;
  Store& s = store();
  if (!s.ready) return false;
  const Slot& entry = s.slots[slot];
  if (entry.generation.load(std::memory_order_seq_cst) != generation) return false;
  view.w = entry.w;
  view.h = entry.h;
  view.colors = entry.colors;
  view.frames = entry.frames;
  view.palette = reinterpret_cast<const uint16_t*>(entry.bytes);
  view.indices = entry.bytes + size_t(entry.colors) * 2;
  return true;
}
