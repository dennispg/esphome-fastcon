#include <cassert>
#include <iostream>
#include "esphome/components/esp32_ble_tracker/esp32_ble_tracker.h"
#include "fastcon_controller.h"
#include "fastcon_light.h"
#include "protocol.h"

using namespace esphome;
using namespace esphome::fastcon;

class TestController : public FastconController
{
public:
    using FastconController::parse_state_device_;
#ifdef USE_FASTCON_DISCOVERY
    using FastconController::discovery_;
#endif
};

static std::vector<uint8_t> state_heartbeat(const std::array<uint8_t, 4> &key, uint8_t id, uint8_t value)
{
    std::vector<uint8_t> frame{0x50, 1, id, 0, 0x22, id, value, 0, 0, 0, 0, 0, 0, 0, 0, 0};
    uint8_t checksum = 0;
    for (auto byte : frame) checksum += byte;
    frame[3] = checksum;
    for (size_t i = 0; i < frame.size(); i++)
        frame[i] ^= i < 4 ? DEFAULT_ENCRYPT_KEY[i] : key[(i - 4) & 3];
    return frame;
}

static void test_explicit_tracker_adopts_state_without_writeback()
{
    FastconController controller;
    const std::array<uint8_t, 4> key{0x31, 0x32, 0x33, 0x34};
    controller.set_mesh_key(key);
    FastconLight bulb(2);
    light::LightState state;
    state.output = &bulb;
    bulb.setup_state(&state);
    bulb.set_controller(&controller);
    controller.register_light(&bulb);
    esp32_ble_tracker::ESPBTDevice device;
    device.manufacturers.push_back({{0xfff0}, state_heartbeat(key, 2, 0xff)});
    Component *component = &controller;
    auto *listener = dynamic_cast<esp32_ble_tracker::ESPBTDeviceListener *>(component);
    if (listener != nullptr) listener->parse_device(device);
    assert(state.current_values.is_on());
    assert(state.current_values.get_brightness() == 1.0f);
    bulb.write_state(&state);
    assert(controller.is_queue_empty());
}

#ifdef USE_FASTCON_DISCOVERY
static void test_state_receive_not_ready_gate()
{
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    controller.set_discovery(&tracker, 4, 30);
    controller.discovery_.phase = DiscoveryPhase::ENUMERATE;
    const std::array<uint8_t, 4> key{0x31, 0x32, 0x33, 0x34};
    controller.set_mesh_key(key);
    FastconLight bulb(2);
    light::LightState state;
    bulb.setup_state(&state);
    bulb.set_controller(&controller);
    controller.register_light(&bulb);
    esp32_ble_tracker::ESPBTDevice device;
    device.manufacturers.push_back({{0xfff0}, state_heartbeat(key, 2, 0xff)});
    assert(!controller.ready());
    assert(!controller.parse_state_device_(device));
    assert(!state.current_values.is_on());
    assert(controller.is_queue_empty());
}
#endif

int main()
{
    test_explicit_tracker_adopts_state_without_writeback();
#ifdef USE_FASTCON_DISCOVERY
    test_state_receive_not_ready_gate();
#endif
    std::cout << "Explicit-key tracker tests passed\n";
}
