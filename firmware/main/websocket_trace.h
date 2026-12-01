#pragma once
#ifndef __ASSEMBLER__
#ifdef __cplusplus
extern "C" {
#endif
void slate_websocket_trace(const char* format, ...);
#ifdef __cplusplus
}
#endif
#define DEBUG_WEBSOCKETS(...) slate_websocket_trace(__VA_ARGS__)
#endif
