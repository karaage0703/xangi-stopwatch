// SPDX-License-Identifier: MIT
#pragma once
#include <cstddef>
#include <cstdint>

constexpr size_t MAX_PET_BYTES = 384 * 1024;
struct PetFrame { const uint8_t* data; size_t size; };
struct PetAnimation { PetFrame frames[8]; size_t count; };
struct PetFrames { PetAnimation idle, recording, thinking, talking; };

enum class PetView { avatar, loading, unavailable, pet };
inline PetView petView(bool petsMode, bool hasPet, bool waiting) {
  if (!petsMode) return PetView::avatar;
  if (hasPet) return PetView::pet;
  return waiting ? PetView::loading : PetView::unavailable;
}

template<class Display> void drawPetFrame(Display& display, const PetFrame& frame) {
  constexpr int width = 288, height = 312, screen = 466;
  display.drawJpg(frame.data, frame.size, (screen - width) / 2, (screen - height) / 2,
                  width, height, 0, 0, 1.5f, 1.5f);
}

inline bool parsePetFrames(const uint8_t* data, size_t size, PetFrames& result) {
  if (!size || size > MAX_PET_BYTES) return false;
  PetFrames parsed{};
  PetAnimation* animations[] = {&parsed.idle, &parsed.recording, &parsed.thinking, &parsed.talking};
  size_t offset = 0;
  for (auto* animation : animations) {
    if (offset == size) return false;
    animation->count = data[offset++];
    if (!animation->count || animation->count > 8) return false;
    for (size_t i = 0; i < animation->count; ++i) {
      if (size - offset < 2) return false;
      size_t length = size_t(data[offset]) | (size_t(data[offset + 1]) << 8);
      offset += 2;
      if (length < 4 || length > size - offset || data[offset] != 0xff ||
          data[offset + 1] != 0xd8 || data[offset + length - 2] != 0xff ||
          data[offset + length - 1] != 0xd9) return false;
      animation->frames[i] = {data + offset, length};
      offset += length;
    }
  }
  if (offset != size) return false;
  result = parsed;
  return true;
}
