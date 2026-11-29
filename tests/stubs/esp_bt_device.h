#pragma once
#include <cstdint>
inline const uint8_t *esp_bt_dev_get_address()
{
    static const uint8_t address[6] = {0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff};
    return address;
}
