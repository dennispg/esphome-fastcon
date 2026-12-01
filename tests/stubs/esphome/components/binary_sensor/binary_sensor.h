#pragma once
#include <vector>
namespace esphome { namespace binary_sensor {
class BinarySensor {
public:
    bool state{false};
    std::vector<bool> published;
    void publish_state(bool value) { state = value; published.push_back(value); }
};
} }
