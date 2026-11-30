#pragma once
#include <cstddef>
#include <string>
namespace esphome {
namespace text_sensor {
class TextSensor {
public:
    std::string state;
    void publish_state(const std::string &new_state) { this->state = new_state; }
    void publish_state(const char *new_state) { this->state = new_state; }
    void publish_state(const char *new_state, size_t len) { this->state.assign(new_state, len); }
};
} // namespace text_sensor
} // namespace esphome
