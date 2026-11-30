#pragma once
#include <cstdint>
namespace esphome {
inline uint32_t test_now = 0;
inline uint32_t millis() { return test_now; }
class Component {
public:
    bool warning = false;
    virtual ~Component() = default;
    virtual void setup() {}
    virtual void loop() {}
    void mark_failed() {}
    void status_set_warning(const char * = nullptr) { warning = true; }
    void status_clear_warning() { warning = false; }
};
class PollingComponent : public Component {
public:
    PollingComponent() : update_interval_(0) {}
    explicit PollingComponent(uint32_t update_interval) : update_interval_(update_interval) {}
    void set_update_interval(uint32_t update_interval) { this->update_interval_ = update_interval; }
    uint32_t get_update_interval() const { return this->update_interval_; }
protected:
    virtual void update() {}
    uint32_t update_interval_;
};
}
