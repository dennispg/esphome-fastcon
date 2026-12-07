#pragma once
#include <string>
namespace esphome {
class Application {
public:
    const std::string &get_name() const { return name_; }
protected:
    std::string name_{"test-bridge"};
};
inline Application App;
}
