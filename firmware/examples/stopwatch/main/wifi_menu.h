// SPDX-License-Identifier: MIT
#pragma once
#include <cstddef>
#include "conversation_menu.h"

constexpr int WIFI_MENU_LEFT = 74, WIFI_MENU_RIGHT = 392;
constexpr int WIFI_MENU_TOP = 93, WIFI_MENU_ROW = 56, WIFI_MENU_HEIGHT = 51;

inline int wifiMenuRow(int x, int y, int count) {
  if (x < WIFI_MENU_LEFT || x >= WIFI_MENU_RIGHT || y < WIFI_MENU_TOP) return -1;
  const int offset = y - WIFI_MENU_TOP;
  return offset / WIFI_MENU_ROW < count && offset % WIFI_MENU_ROW < WIFI_MENU_HEIGHT
      ? offset / WIFI_MENU_ROW : -1;
}

template<class Display, class Text>
Text wifiMenuLabel(Display& display, Text label, int width) {
  for (size_t i = 0; i < label.length(); ++i) {
    const auto c = static_cast<unsigned char>(label[i]);
    if (c < 32 || c == 127) label[i] = '?';
  }
  if (display.textWidth(label) <= width) return label;
  while (label.length()) {
    size_t end = label.length() - 1;
    while (end && (static_cast<unsigned char>(label[end]) & 0xc0) == 0x80) --end;
    label.remove(end);
    Text shortened = label + "…";
    if (display.textWidth(shortened) <= width) return shortened;
  }
  return label;
}

template<class Display, class Text>
void drawWifiMenu(Display& display, const Text* ssids, int count, int activeRow, const char* notice) {
  display.fillScreen(TFT_BLACK);
  display.setTextDatum(middle_center);
  display.setTextColor(TFT_WHITE);
  display.setFont(&fonts::lgfxJapanGothic_28);
  display.drawString("Wi-Fi", 233, 60);
  display.setFont(&fonts::lgfxJapanGothic_20);
  for (int i = 0; i < count; ++i) {
    const int y = WIFI_MENU_TOP + WIFI_MENU_ROW * i;
    const bool active = i == activeRow;
    display.fillRoundRect(WIFI_MENU_LEFT, y, WIFI_MENU_RIGHT - WIFI_MENU_LEFT,
                          WIFI_MENU_HEIGHT, 12, active ? TFT_CYAN : TFT_DARKGREY);
    display.setTextColor(active ? TFT_BLACK : TFT_WHITE);
    display.drawString(wifiMenuLabel(display, ssids[i], active ? 214 : 290),
                       active ? 198 : 233, y + WIFI_MENU_HEIGHT / 2);
    if (active) display.drawString("選択中", 344, y + WIFI_MENU_HEIGHT / 2);
  }
  display.setTextColor(TFT_WHITE);
  if (!count) display.drawString("USBでWi-Fiを登録してください", 233, 231);
  display.drawString(notice ? notice : MENU_BACK_HINT, 233, 403);
}
