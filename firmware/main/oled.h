#pragma once
void oled_start();

// Poll until the draw task has blanked the screen and stopped using SPI. No restart.
bool oled_stop();
void oled_test_pattern();
void oled_step_clock();
void oled_flip();
void oled_send_screen();
