#pragma once
#include <array>
#include <map>
#include <string>
#include <utility>
#include <vector>
namespace esphome {
namespace api {
// Whether an API client is connected, and every event fired while one was
inline bool test_api_connected = true;
inline std::vector<std::pair<std::string, std::map<std::string, std::string>>> test_events;
class CustomAPIDevice {
public:
    bool is_connected() const { return test_api_connected; }
    template<typename T, typename... Ts>
    void register_service(void (T::*)(Ts...), const std::string &, const std::array<std::string, sizeof...(Ts)> &) {}
    void fire_homeassistant_event(const std::string &name, const std::map<std::string, std::string> &data)
    {
        test_events.emplace_back(name, data);
    }
};
}
}
