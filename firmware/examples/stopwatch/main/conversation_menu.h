// SPDX-License-Identifier: MIT
#pragma once
#include <cstdlib>

enum class MenuAction { none, newConversation, avatar, pets, wifi };

struct MenuButton {
  int x, y, width, height;
  constexpr bool contains(int px, int py) const {
    return px >= x && px < x + width && py >= y && py < y + height;
  }
};

constexpr int MENU_BUTTON_WIDTH = 152, MENU_BUTTON_HEIGHT = 70;
constexpr MenuButton newConversationButton(bool hasWifi) {
  return {hasWifi ? 76 : 157, 111, MENU_BUTTON_WIDTH, MENU_BUTTON_HEIGHT};
}
constexpr MenuButton WIFI_BUTTON{238, 111, MENU_BUTTON_WIDTH, MENU_BUTTON_HEIGHT};
constexpr MenuButton AVATAR_BUTTON{76, 245, MENU_BUTTON_WIDTH, MENU_BUTTON_HEIGHT};
constexpr MenuButton PETS_BUTTON{238, 245, MENU_BUTTON_WIDTH, MENU_BUTTON_HEIGHT};
constexpr char MENU_BACK_HINT[] = "上下スワイプで戻る";

inline int menuSwipe(int dx, int dy) {
  if (std::abs(dy) < 60 || std::abs(dy) <= std::abs(dx) * 3 / 2) return 0;
  return dy > 0 ? 1 : -1;
}

inline MenuAction menuTap(int x, int y, bool canReset, bool hasWifi) {
  if (canReset && newConversationButton(hasWifi).contains(x, y)) return MenuAction::newConversation;
  if (hasWifi && WIFI_BUTTON.contains(x, y)) return MenuAction::wifi;
  if (AVATAR_BUTTON.contains(x, y)) return MenuAction::avatar;
  if (PETS_BUTTON.contains(x, y)) return MenuAction::pets;
  return MenuAction::none;
}

enum class MenuButtonState { normal, selected, disabled };

template<class Display>
void drawMenuButton(Display& display, MenuButton button, const char* label,
                    MenuButtonState state = MenuButtonState::normal) {
  if (state == MenuButtonState::disabled) {
    display.drawRoundRect(button.x, button.y, button.width, button.height, 14, TFT_DARKGREY);
    display.setTextColor(TFT_DARKGREY);
  } else {
    const bool selected = state == MenuButtonState::selected;
    display.fillRoundRect(button.x, button.y, button.width, button.height, 14,
                          selected ? TFT_CYAN : TFT_DARKGREY);
    display.setTextColor(selected ? TFT_BLACK : TFT_WHITE);
  }
  display.drawString(label, button.x + button.width / 2, button.y + button.height / 2);
}

template<class Display> void drawConversationMenu(Display& display, bool pets, bool canReset, bool hasPet, bool hasWifi) {
  display.fillScreen(TFT_BLACK);
  display.setTextDatum(middle_center);
  display.setTextColor(TFT_WHITE);
  display.setFont(&fonts::lgfxJapanGothic_28);
  display.drawString("メニュー", 233, 58);
  display.setFont(&fonts::lgfxJapanGothic_24);
  drawMenuButton(display, newConversationButton(hasWifi), "新しい会話",
                 canReset ? MenuButtonState::normal : MenuButtonState::disabled);
  if (hasWifi) drawMenuButton(display, WIFI_BUTTON, "Wi-Fi");
  display.setTextColor(TFT_WHITE);
  display.setFont(&fonts::lgfxJapanGothic_20);
  display.drawString("表示モード", 233, 213);
  display.setFont(&fonts::lgfxJapanGothic_24);
  drawMenuButton(display, AVATAR_BUTTON, "アバター",
                 pets ? MenuButtonState::normal : MenuButtonState::selected);
  drawMenuButton(display, PETS_BUTTON, hasPet ? "Pets" : "Pets 未表示",
                 pets ? MenuButtonState::selected : MenuButtonState::normal);
  display.setFont(&fonts::lgfxJapanGothic_20);
  display.setTextColor(TFT_WHITE);
  display.drawString(MENU_BACK_HINT, 233, 365);
}
