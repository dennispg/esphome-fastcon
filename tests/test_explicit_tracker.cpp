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
    using FastconController::queue_;
    using FastconController::GROUP_ON_QUEUE_KEY;
    using FastconController::GROUP_QUEUE_KEY;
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

static void test_explicit_on_air_state()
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
    device.mac = 0x112233445566;
    device.manufacturers.push_back({{0xfff0}, encode_discovery_command(5, 1, {0x22, 2, 0xff}, key, key[3])});
    assert(controller.parse_device(device));
    assert(state.current_values.is_on() && state.current_values.get_brightness() == 1.0f);
    bulb.write_state(&state);
    assert(controller.is_queue_empty());
    device.manufacturers[0].data = encode_discovery_command(5, 2, {0x22, 2, 0xbf}, key, key[3]);
    assert(controller.parse_device(device));
    assert(state.current_values.get_brightness() < 1.0f);
    bulb.write_state(&state);
    assert(controller.is_queue_empty());
    const auto brightness = state.current_values.get_brightness();
    for (size_t offset : {size_t(0), size_t(3), size_t(23)}) {
        device.manufacturers[0].data[offset] ^= 1;
        assert(!controller.parse_device(device));
        assert(state.current_values.get_brightness() == brightness);
        device.manufacturers[0].data[offset] ^= 1;
    }
    device.mac = 0xaabbccddeeff;
    device.manufacturers[0].data = encode_discovery_command(5, 3, {0x22, 2, 0xff}, key, key[3]);
    assert(!controller.parse_device(device));
    assert(state.current_values.get_brightness() == brightness);
    assert(controller.is_queue_empty());
}

class TestLight : public FastconLight
{
public:
    using FastconLight::FastconLight;
    using FastconLight::scene_sent_;
    using FastconLight::boot_write_pending_;
};

static void test_group_scene_partial_queue()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_max_queue_size(2);
    TestLight group(0);
    group.set_group_id(1);
    group.set_controller(&controller);
    group.boot_write_pending_ = false;
    FastconLight member(1);
    light::LightState member_state;
    member_state.output = &member;
    group.add_member(&member_state);
    FastconScene scene{false, 50, {1, 2}};

    controller.queueCommand(9, controller.single_control(9, {0xff}));
    group.start_scene(&scene);
    assert(controller.queue_.size() == 1);
    assert(controller.queue_[0].light_id == 9);
    assert(!group.scene_sent_);

    controller.clear_queue();
    group.start_scene(&scene);
    assert(group.scene_sent_);
    assert(controller.queue_.size() == 2);
    assert(controller.queue_[0].light_id == TestController::GROUP_ON_QUEUE_KEY + 1);
    assert(controller.queue_[1].light_id == TestController::GROUP_QUEUE_KEY + 1);
}

static void test_group_steady_queue(bool full)
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_max_queue_size(2);
    FastconLight member(1);
    light::LightState member_state;
    member_state.output = &member;
    member.setup_state(&member_state);
    member.set_controller(&controller);
    controller.register_light(&member);
    member.write_state(&member_state);
    controller.clear_queue();

    FastconLight group(0);
    light::LightState group_state;
    group_state.output = &group;
    group.setup_state(&group_state);
    group.set_controller(&controller);
    group.set_group_id(2);
    group.add_member(&member_state);
    group.write_state(&group_state); // boot restoration

    controller.queueCommand(8, controller.single_control(8, {0xff}));
    if (full)
        controller.queueCommand(9, controller.single_control(9, {0xff}));
    group_state.current_values.set_state(true);
    group_state.remote_values = group_state.current_values;
    group.write_state(&group_state);
    const bool member_on = member_state.current_values.is_on();
    if (full) {
        assert(controller.queue_.size() == 2);
        assert(controller.queue_[0].light_id == 8 && controller.queue_[1].light_id == 9);
        assert(!member_on);
        controller.clear_queue();
        member_state.current_values.set_state(true);
        member_state.remote_values = member_state.current_values;
        member.write_state(&member_state);
        assert(controller.queue_.size() == 1 && controller.queue_[0].light_id == 1);
    } else {
        assert(member_on);
        assert(controller.queue_.size() == 2);
        assert(controller.queue_[0].light_id == 8);
        assert(controller.queue_[1].light_id == TestController::GROUP_QUEUE_KEY + 2);
        member.write_state(&member_state);
        assert(controller.queue_.size() == 2);
        assert(controller.queue_[1].light_id == TestController::GROUP_QUEUE_KEY + 2);
    }
}

int main(int argc, char **argv)
{
    if (argc > 1) {
        if (std::string(argv[1]) == "group-steady-full") { test_group_steady_queue(true); return 0; }
        if (std::string(argv[1]) == "group-steady-room") { test_group_steady_queue(false); return 0; }
        if (std::string(argv[1]) == "group-scene-partial-queue") {
            test_group_scene_partial_queue();
            return 0;
        }
        if (std::string(argv[1]) != "on-air") return 2;
        test_explicit_on_air_state();
        return 0;
    }
    test_group_steady_queue(true);
    test_group_steady_queue(false);
    test_group_scene_partial_queue();
    test_explicit_on_air_state();
    test_explicit_tracker_adopts_state_without_writeback();
#ifdef USE_FASTCON_DISCOVERY
    test_state_receive_not_ready_gate();
#endif
    std::cout << "Explicit-key tracker tests passed\n";
}
