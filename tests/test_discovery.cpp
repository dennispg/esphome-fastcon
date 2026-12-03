#include <cassert>
#include <cstdlib>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <unistd.h>
#include "fastcon_controller.h"
#include "fastcon_discovery_entity.h"
#include "fastcon_light.h"
#include "protocol.h"

using namespace esphome;
using namespace esphome::fastcon;

class TestController : public FastconController
{
public:
    using FastconController::discovery_;
    using FastconController::confirm_bulb_;
    using FastconController::generate_command;
    using FastconController::mesh_key_;
    using FastconController::probe_id_;
    using FastconController::discovery_io_;
    using FastconController::discovery_io_started_;
    using FastconController::DiscoveryIO;
    using FastconController::send_discovery_round_;
    using FastconController::finish_discovery_;
    using FastconController::discovery_exit_on_state_;
    using FastconController::finish_discovery_round_;
    using FastconController::save_discovery_;
    using FastconController::queue_;
    using FastconController::discovery_failed_;
    using FastconController::failure_reported_;
    using FastconController::mesh_key_confirmed_;
    using FastconController::repair_seen_;
    using FastconController::repair_attempts_;
    using FastconController::discovery_stopped_;
    using FastconController::tracker_;
    using FastconController::adv_state_;
    using FastconController::AdvertiseState;
    bool auto_stop_completion{true};
    bool auto_raw_completion{true};
    bool start_completion_pending{false};
    void gap_event_handler(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param)
    {
        if (event == ESP_GAP_BLE_ADV_START_COMPLETE_EVT)
            start_completion_pending = false;
        FastconController::gap_event_handler(event, param);
    }
    void loop() override
    {
        const auto calls = test_stop_advertising_calls;
        const auto starts = test_start_advertise_calls;
        const auto configs = test_advertisements.size();
        FastconController::loop();
        if (auto_raw_completion && configs != test_advertisements.size() && test_advertise_result == ESP_OK)
        {
            esp_ble_gap_cb_param_t raw{};
            gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
        }
        if (starts != test_start_advertise_calls && test_start_advertise_result == ESP_OK)
            start_completion_pending = true;
        if (calls != test_stop_advertising_calls && start_completion_pending)
        {
            esp_ble_gap_cb_param_t started{};
            gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        }
        if (auto_stop_completion && calls != test_stop_advertising_calls && test_stop_advertising_result == ESP_OK)
        {
            esp_ble_gap_cb_param_t stopped{};
            gap_event_handler(ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT, &stopped);
        }
    }
};

static std::vector<uint8_t> heartbeat(const std::array<uint8_t, 4> &key, uint8_t id)
{
    std::vector<uint8_t> frame{0x30, 1, key[3], 0, 0x34, id, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0};
    uint8_t checksum = 0;
    for (auto byte : frame) checksum += byte;
    frame[3] = checksum;
    for (size_t i = 0; i < frame.size(); i++)
        frame[i] ^= i < 4 ? DEFAULT_ENCRYPT_KEY[i] : key[(i - 4) & 3];
    return frame;
}

static std::vector<uint8_t> state_heartbeat(const std::array<uint8_t, 4> &key, uint8_t id, uint8_t value,
                                             bool safe_key_from_mesh = false)
{
    const uint8_t safe_key = safe_key_from_mesh ? key[3] : id;
    std::vector<uint8_t> frame{0x50, 1, safe_key, 0, 0x22, id, value, 0, 0, 0, 0, 0, 0, 0, 0, 0};
    uint8_t checksum = 0;
    for (size_t i = 0; i < frame.size(); i++) if (i != 3) checksum += frame[i];
    frame[3] = checksum;
    for (size_t i = 0; i < frame.size(); i++)
        frame[i] ^= i < 4 ? DEFAULT_ENCRYPT_KEY[i] : key[(i - 4) & 3];
    return frame;
}

static void receive(TestController &controller, const std::vector<uint8_t> &frame, uint64_t mac = 1)
{
    esp32_ble_tracker::ESPBTDevice device;
    device.mac = mac;
    device.manufacturers.push_back({{0xfff0}, frame});
    controller.parse_device(device);
}

static void round(TestController &controller, esp32_ble_tracker::ESP32BLETracker &tracker,
                  const std::vector<uint8_t> &reply = {})
{
    bool scanned = false;
    for (int i = 0; i < 400; i++)
    {
        test_now += 10;
        controller.loop();
        tracker.tick(controller);
        if (controller.discovery_io_ == TestController::DiscoveryIO::SCAN)
        {
            scanned = true;
            if (!reply.empty()) receive(controller, reply);
        }
        if (controller.discovery_io_ == TestController::DiscoveryIO::STOPPING && !tracker.scanning)
            controller.on_scan_end();
        if (controller.ready() || (scanned && controller.discovery_io_ == TestController::DiscoveryIO::REST))
            return;
    }
    assert(false && "nonblocking scan round did not finish");
}

static void prepare(TestController &controller, esp32_ble_tracker::ESP32BLETracker &tracker, uint8_t max = 4,
                    uint32_t timeout = 30)
{
    controller.set_preference_key(1);
    controller.set_discovery(&tracker, max, timeout);
    controller.setup();
}

static std::vector<uint8_t> decode_control(const std::vector<uint8_t> &packet);

// The command sequence is body[1] of the advertised tail: whitened and
// factory-keyed, at offset 7 (3 magic + 3 address + 1). decode_control starts
// at body[4] and cannot see it.
static uint8_t sequence_of(const std::vector<uint8_t> &packet)
{
    std::vector<uint8_t> rf(15, 0);
    rf.insert(rf.end(), packet.begin(), packet.end());
    WhiteningContext ctx;
    whitening_init(0x25, ctx);
    whitening_encode(rf, ctx);
    return rf[22] ^ DEFAULT_ENCRYPT_KEY[1];
}

// Unique per-run scratch directory so concurrent test runs cannot collide.
static std::string sequence_test_dir()
{
    const char *tmpdir = getenv("TMPDIR");
    std::string template_path = (tmpdir != nullptr && *tmpdir != '\0') ? tmpdir : "/tmp";
    template_path += "/fastcon-seq-XXXXXX";
    const char *dir = mkdtemp(&template_path[0]);
    assert(dir != nullptr);
    return std::string(dir);
}

static void check_sequence_resumed(uint8_t seq, uint8_t first, uint8_t second, const char *message)
{
    // Past the whole recorded window, not merely different from two values.
    assert(seq != first && seq != second && seq > second && message);
}

static void sequence_child_phase2(uint8_t first, uint8_t second, const char *message)
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    const uint8_t seq = sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff}));
    check_sequence_resumed(seq, first, second, message);
}

static void test_sequence_reboot_phase2()
{
    const char *path = std::getenv("FASTCON_SEQUENCE_STATE");
    assert(path != nullptr);
    std::ifstream state(path, std::ios::binary);
    uint8_t first = 0, second = 0;
    assert(state.read(reinterpret_cast<char *>(&first), 1) && state.read(reinterpret_cast<char *>(&second), 1));
    sequence_child_phase2(first, second, "command sequence reused across reboot");
}

static void test_sequence_save_failure_phase2()
{
    const char *path = std::getenv("FASTCON_SEQUENCE_STATE");
    assert(path != nullptr);
    std::ifstream state(path, std::ios::binary);
    uint8_t first = 0, second = 0;
    assert(state.read(reinterpret_cast<char *>(&first), 1) && state.read(reinterpret_cast<char *>(&second), 1));
    sequence_child_phase2(first, second, "unpersisted reservation block was reused across reboot");
}

static void test_sequence_reboot(const char *executable)
{
    const std::string dir = sequence_test_dir();
    const std::string store = dir + "/sequence.preferences";
    const std::string state = dir + "/sequence.state";
    setenv("FASTCON_TEST_PREFERENCES", store.c_str(), 1);
    setenv("FASTCON_SEQUENCE_STATE", state.c_str(), 1);
    test_preferences.clear();
    std::remove(store.c_str());
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    const uint8_t a = sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff}));
    const uint8_t b = sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff}));
    {
        std::ofstream out(state, std::ios::binary);
        assert(out);
        out.put(static_cast<char>(a));
        out.put(static_cast<char>(b));
        out.close();
        assert(out);
    }
    const std::string command = std::string("FASTCON_TEST_PREFERENCES=") + store + " FASTCON_SEQUENCE_STATE=" + state +
                                " " + executable + " sequence-phase2";
    assert(std::system(command.c_str()) == 0);
    std::remove(store.c_str());
    std::remove(state.c_str());
}

static void test_sequence_save_failure(const char *executable)
{
    // The first command's reservation save hits a (transient) NVS failure; the
    // retry before the next command must persist the block so a reboot resumes
    // past it instead of reusing it.
    const std::string dir = sequence_test_dir();
    const std::string store = dir + "/sequence.preferences";
    const std::string state = dir + "/sequence.state";
    setenv("FASTCON_TEST_PREFERENCES", store.c_str(), 1);
    setenv("FASTCON_SEQUENCE_STATE", state.c_str(), 1);
    test_preferences.clear();
    std::remove(store.c_str());
    test_storage_ok = false;
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    const uint8_t a = sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff}));
    test_storage_ok = true;
    const uint8_t b = sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff}));
    {
        std::ofstream out(state, std::ios::binary);
        assert(out);
        out.put(static_cast<char>(a));
        out.put(static_cast<char>(b));
        out.close();
        assert(out);
    }
    const std::string command = std::string("FASTCON_TEST_PREFERENCES=") + store + " FASTCON_SEQUENCE_STATE=" + state +
                                " " + executable + " sequence-save-failure";
    assert(std::system(command.c_str()) == 0);
    std::remove(store.c_str());
    std::remove(state.c_str());
}

static void test_sequence_invalid_store()
{
    // Missing, zero, 255 (the reservation-end encoding), and wrong-size values
    // all fall back to a fresh reservation starting at 1.
    struct Case
    {
        uint8_t value;
        bool present;
        bool one_byte;
    };
    const Case cases[] = {
        {0, false, true},
        {0, true, true},
        {255, true, true},
        {7, true, false},
    };
    for (const Case &c : cases)
    {
        const std::string dir = sequence_test_dir();
        setenv("FASTCON_TEST_PREFERENCES", (dir + "/sequence.preferences").c_str(), 1);
        test_preferences.clear();
        if (c.present)
            test_preferences[0x53455131] = c.one_byte ? std::vector<uint8_t>{c.value}
                                                      : std::vector<uint8_t>{c.value, 0xab};
        TestController controller;
        controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        assert(sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff})) == 1);
    }
}

static void test_sequence_block_exhaustion()
{
    // A continuous run consumes the reservation in order and re-reserves a
    // fresh block at the end without a gap; the persisted value tracks it.
    const std::string dir = sequence_test_dir();
    setenv("FASTCON_TEST_PREFERENCES", (dir + "/sequence.preferences").c_str(), 1);
    test_preferences.clear();
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    for (int i = 0; i < 34; i++)
        assert(sequence_of(controller.generate_command(1, 1, {0x22, 1, 0xff})) == static_cast<uint8_t>(i + 1));
    uint8_t stored = 0;
    auto preference = global_preferences->make_preference<uint8_t>(0x53455131, false);
    assert(preference.load(&stored) && stored == 64);
}

static void test_restored_slot_conflicts_with_explicit_light()
{
    test_preferences.clear();
    TestController first;
    esp32_ble_tracker::ESP32BLETracker first_tracker;
    FastconLight first_slot(0);
    first_slot.set_slot(1);
    first_slot.set_controller(&first);
    first.register_light(&first_slot);
    prepare(first, first_tracker, 1);
    const auto key = first.mesh_key_;
    const std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                       0x2a, 0xa8, DEFAULT_ENCRYPT_KEY[0], DEFAULT_ENCRYPT_KEY[1],
                                       DEFAULT_ENCRYPT_KEY[2], DEFAULT_ENCRYPT_KEY[3]};
    round(first, first_tracker, factory);
    round(first, first_tracker, heartbeat(key, 1));
    assert(first.ready() && first_slot.get_light_id() == 1);
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    DiscoveryRecord before{};
    assert(pref.load(&before) && before.key == key && before.bulbs[0].claimed && before.bulbs[0].light_id == 1);

    TestController second;
    esp32_ble_tracker::ESP32BLETracker second_tracker;
    FastconLight second_slot(0), explicit_light(1);
    second_slot.set_slot(1);
    second_slot.set_controller(&second);
    explicit_light.set_controller(&second);
    second.register_light(&second_slot);
    second.register_light(&explicit_light);
    prepare(second, second_tracker, 1);
    assert(second.ready() && explicit_light.get_light_id() == 1);
    assert(second_slot.get_light_id() == 0 && second_slot.warning);
    DiscoveryRecord during{};
    assert(pref.load(&during) && during.key == before.key && during.count == before.count &&
           during.bulbs[0].claimed == before.bulbs[0].claimed &&
           during.bulbs[0].light_id == before.bulbs[0].light_id && during.bulbs[0].did == before.bulbs[0].did);
    light::LightState slot_state;
    second_slot.setup_state(&slot_state);
    second_slot.write_state(&slot_state);
    slot_state.current_values.state = true;
    slot_state.remote_values = slot_state.current_values;
    second_slot.write_state(&slot_state);
    assert(second.is_queue_empty());

    TestController third;
    esp32_ble_tracker::ESP32BLETracker third_tracker;
    FastconLight third_slot(0);
    third_slot.set_slot(1);
    third_slot.set_controller(&third);
    third.register_light(&third_slot);
    prepare(third, third_tracker, 1);
    assert(third.ready() && third.mesh_key_ == key && third_slot.get_light_id() == 1 && !third_slot.warning);
}

static std::vector<uint8_t> decode_control(const std::vector<uint8_t> &packet)
{
    std::vector<uint8_t> rf(15, 0);
    rf.insert(rf.end(), packet.begin(), packet.end());
    WhiteningContext ctx;
    whitening_init(0x25, ctx);
    whitening_encode(rf, ctx);
    const std::array<uint8_t, 4> key{0x31, 0x32, 0x33, 0x34};
    for (size_t i = 25; i < 37; i++) rf[i] ^= key[(i - 25) & 3];
    return std::vector<uint8_t>(rf.begin() + 25, rf.begin() + 37);
}

static void test_replaced_color_write()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_max_queue_size(1);
    controller.set_repeat_count(1);
    FastconLight bulb(1);
    bulb.set_controller(&controller);
    light::LightState state;
    bulb.setup_state(&state);
    state.current_values.red = 0;
    state.current_values.green = 0;
    state.current_values.blue = 1;
    bulb.write_state(&state); // restore OFF blue
    state.current_values.state = true;
    bulb.write_state(&state);
    bulb.write_state(&state); // explicit resend forces full blue
    assert(decode_control(controller.queue_.front().data)[0] == 0x72);
    controller.loop(); // blue was actually advertised
    esp_ble_gap_cb_param_t started{};
    started.adv_start_cmpl.status = ESP_BT_STATUS_SUCCESS;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    test_now += 1000; controller.loop();
    test_now += 1000; controller.loop();
    state.current_values.state = false;
    bulb.write_state(&state);
    controller.loop(); // off was actually advertised
    test_now += 1000; controller.loop();
    test_now += 1000; controller.loop();

    state.current_values.red = 1;
    state.current_values.blue = 0;
    state.current_values.state = true;
    bulb.write_state(&state);
    state.current_values.state = false;
    bulb.write_state(&state);
    state.current_values.state = true;
    bulb.write_state(&state);
    assert(controller.queue_.size() == 1);
    const auto red = decode_control(controller.queue_.front().data);
    assert(red[0] == 0x72 && red[1] == 1 && red[2] == 0xff && red[3] == 0 && red[4] == 0xff && red[5] == 0);
    controller.loop();
    assert(decode_control(std::vector<uint8_t>(test_advertisements.back().begin() + 7,
                                               test_advertisements.back().end())) == red);
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    test_now += 1000; controller.loop();
    test_now += 1000; controller.loop();
    state.current_values.state = false;
    bulb.write_state(&state);
    controller.loop();
    test_now += 1000; controller.loop();
    test_now += 1000; controller.loop();
    state.current_values.state = true;
    bulb.write_state(&state);
    assert(controller.queue_.size() == 1);
    const auto short_on = decode_control(controller.queue_.front().data);
    assert(short_on[0] == 0x22 && short_on[1] == 1 && short_on[2] == 0xff);
    controller.loop();
    assert(decode_control(std::vector<uint8_t>(test_advertisements.back().begin() + 7,
                                               test_advertisements.back().end())) == short_on);
}

// Capture actual configured advertisements, confirming each start before advancing time.
static std::vector<std::vector<uint8_t>> drain_controls(TestController &controller)
{
    std::vector<std::vector<uint8_t>> frames;
    esp_ble_gap_cb_param_t started{};
    started.adv_start_cmpl.status = ESP_BT_STATUS_SUCCESS;
    for (int i = 0; i < 100; i++)
    {
        const auto before = test_advertisements.size();
        controller.loop();
        if (test_advertisements.size() != before)
        {
            const auto &ad = test_advertisements.back();
            frames.push_back(decode_control(std::vector<uint8_t>(ad.begin() + 7, ad.end())));
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        }
        test_now += 1000;
    }
    return frames;
}

static void test_group_replacement_order()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.send_group(0, {0xff}, {1, 2, 3});
    controller.send_group(2, {0xff}, {1, 2});
    controller.send_group(0, {0x00}, {1, 2, 3});
    const auto frames = drain_controls(controller);
    assert(frames.size() == 2);
    assert(frames[0][3] == 2 && frames[0][4] == 0xff);
    assert(frames[1][3] == 0 && frames[1][4] == 0x00);
    bool lights[] = {false, false, false};
    for (const auto &frame : frames)
        for (int i = 0; i < 3; i++)
            if (frame[3] == 0 || (frame[3] == 2 && i < 2)) lights[i] = frame[4] != 0;
    assert(!lights[0] && !lights[1] && !lights[2]);
}

static void test_numbered_group_replacement_order()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.send_group(1, {0xff}, {1, 2});
    controller.send_group(2, {0xff}, {2, 3});
    controller.send_group(1, {0x00}, {1, 2});
    const auto frames = drain_controls(controller);
    assert(frames.size() == 2);
    assert(frames[0][3] == 2 && frames[0][4] == 0xff);
    assert(frames[1][3] == 1 && frames[1][4] == 0x00);
    bool lights[] = {false, false, false};
    for (const auto &frame : frames)
        for (int i = 0; i < 3; i++)
            if ((frame[3] == 1 && i < 2) || (frame[3] == 2 && i > 0)) lights[i] = frame[4] != 0;
    assert(!lights[0] && !lights[1] && lights[2]);
}

static void test_replaced_repeats_and_single_light()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_repeat_count(3);
    controller.send_group(0, {0xff}, {1, 2});
    controller.send_group(0, {0x00}, {1, 2});
    auto frames = drain_controls(controller);
    assert(frames.size() == 3);
    for (const auto &frame : frames) assert(frame[3] == 0 && frame[4] == 0);

    // Supersede an already-transmitted ON and its pending round-robin repeat.
    controller.send_group(0, {0xff}, {1, 2});
    controller.loop();
    esp_ble_gap_cb_param_t started{};
    started.adv_start_cmpl.status = ESP_BT_STATUS_SUCCESS;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    controller.send_group(0, {0x00}, {1, 2});
    frames = drain_controls(controller);
    assert(frames.size() == 3);
    for (const auto &frame : frames) assert(frame[3] == 0 && frame[4] == 0);

    // Distinct unreplaced commands still repeat in round-robin order.
    controller.set_repeat_count(2);
    controller.send_group(1, {0xff}, {1});
    controller.send_group(2, {0xff}, {2});
    frames = drain_controls(controller);
    assert(frames.size() == 4);
    assert(frames[0][3] == 1 && frames[1][3] == 2 && frames[2][3] == 1 && frames[3][3] == 2);

    controller.set_repeat_count(1);
    FastconLight bulb(1);
    bulb.set_controller(&controller);
    light::LightState state;
    bulb.setup_state(&state);
    bulb.write_state(&state);
    state.current_values.state = true;
    state.current_values.brightness = 0.5f;
    bulb.write_state(&state);
    state.current_values.state = false;
    bulb.write_state(&state);
    frames = drain_controls(controller);
    assert(frames.size() == 1);
    assert(frames[0][1] == 1 && frames[0][2] == 0);
}

class TestLight : public FastconLight
{
public:
    using FastconLight::FastconLight;
    using FastconLight::shown_;
};

static void test_color_in_flight_scope()
{
    // This branch previously checked the global active callback only. Exercise
    // active AND queued commands, with own/member colors retained in full.
    for (bool active : {true, false})
    {
        for (int source : {0, 1, 2, 3, 4}) // unrelated, own, member group, unrelated group, all
        {
            TestController controller;
            controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
            TestLight bulb(1), other(2), group(0), unrelated_group(0);
            light::LightState state, other_state;
            state.output = &bulb;
            other_state.output = &other;
            bulb.set_controller(&controller);
            other.set_controller(&controller);
            bulb.setup_state(&state);
            other.setup_state(&other_state);
            controller.register_light(&bulb);
            controller.register_light(&other);
            group.set_controller(&controller);
            group.set_group_id(1);
            group.add_member(&state);
            controller.register_group(&group);
            unrelated_group.set_controller(&controller);
            unrelated_group.set_group_id(2);
            unrelated_group.add_member(&other_state);
            controller.register_group(&unrelated_group);
            bulb.write_state(&state); // remember restored off color
            controller.clear_queue();
            if (source < 2)
            {
                const auto id = source == 0 ? 2 : 1;
                controller.queueCommand(id, controller.single_control(id, {0xff, 1, 2, 3, 0, 0}), [] {});
            }
            else
            {
                const uint8_t id = source == 2 ? 1 : source == 3 ? 2 : 0;
                controller.send_group(id, {0xff, 1, 2, 3, 0, 0}, source == 3 ? std::vector<uint8_t>{2} :
                                                                                         std::vector<uint8_t>{1}, [] {});
            }
            if (active)
                controller.loop(); // raw confirmed; start still pending
            assert(controller.color_in_flight(&group) == (source == 1 || source == 2 || source == 4));
            assert(controller.color_in_flight(&unrelated_group) == (source == 0 || source == 3 || source == 4));
            state.current_values.state = true;
            bulb.write_state(&state);
            assert(controller.queue_.back().light_id == 1);
            const auto data = decode_control(controller.queue_.back().data);
            const bool related = source == 1 || source == 2 || source == 4;
            assert(data[0] == (related ? 0x72 : 0x22) &&
                   "only this light's own or covering-group pending color can require full on");
        }
    }
}

static void test_color_scope_keeps_send_members()
{
    TestController controller;
    TestLight bulb(1), other(2), all(0);
    light::LightState state;
    state.output = &bulb;
    bulb.set_controller(&controller);
    other.set_controller(&controller);
    all.set_controller(&controller);
    all.set_group_id(0);
    all.add_member(&state); // UI mirrors a subset; the broadcast still covers all bulbs
    controller.queueCommand(2, controller.single_control(2, {0xff, 1, 2, 3, 0, 0}), [] {});
    assert(controller.color_in_flight(&all) && "group 0 overlaps all targets, not just declared mirrors");
    controller.clear_queue();
    controller.send_group(7, {0xff, 1, 2, 3, 0, 0}, {1}, [] {});
    assert(controller.color_in_flight(&bulb) && !controller.color_in_flight(&other) &&
           "send_group membership must be available without a registered group entity");
    controller.loop();
    controller.send_group(7, {0xff, 1, 2, 3, 0, 0}, {2}, [] {});
    assert(controller.color_in_flight(&bulb) && controller.color_in_flight(&other) &&
           "active and replacement commands retain their own membership snapshots");
}

static void test_short_group_on_remembers_brightness()
{
    for (int result : {0, 1, 2}) // success, rejected raw data, rejected start
    {
        TestController controller;
        controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        controller.auto_raw_completion = false;
        TestLight bulb(1), unknown(2), group(0);
        light::LightState state, unknown_state, group_state;
        state.output = &bulb;
        unknown_state.output = &unknown;
        group_state.output = &group;
        bulb.setup_state(&state);
        unknown.setup_state(&unknown_state);
        group.setup_state(&group_state);
        bulb.set_controller(&controller);
        unknown.set_controller(&controller);
        group.set_controller(&controller);
        group.set_group_id(1);
        group.add_member(&state);
        group.add_member(&unknown_state);
        controller.register_light(&bulb);
        controller.register_light(&unknown);
        controller.register_group(&group);
        state.current_values.brightness = 0.25f;
        state.current_values.red = 0;
        state.remote_values = state.current_values;
        bulb.write_state(&state);
        unknown.write_state(&unknown_state);
        unknown.shown_.clear(); // no confirmed color baseline for this bulb
        controller.clear_queue();
        group_state.current_values.brightness = 0.75f;
        group_state.remote_values = group_state.current_values;
        group.write_state(&group_state); // restore group baseline without broadcasting
        const auto before = bulb.shown_;
        group_state.current_values.state = true;
        group_state.remote_values = group_state.current_values;
        group.write_state(&group_state);
        assert(controller.queue_.size() == 1);
        const auto command = decode_control(controller.queue_.front().data);
        assert(command[0] == 0x43 && "plain group on must be short");
        bulb.write_state(&state); // adapter LightCall::perform does not invoke write_state
        unknown.write_state(&unknown_state);
        assert(controller.queue_.size() == 1 && bulb.shown_ == before);
        assert(!controller.color_in_flight(&bulb) && "short brightness callback is not a pending color");
        controller.loop();
        esp_ble_gap_cb_param_t raw{}, started{};
        raw.adv_data_raw_cmpl.status = result == 1 ? 1 : ESP_BT_STATUS_SUCCESS;
        started.adv_start_cmpl.status = result == 2 ? 1 : ESP_BT_STATUS_SUCCESS;
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
        assert(bulb.shown_ == before && "raw completion alone cannot update baseline");
        controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        auto expected = before;
        if (result == 0)
            expected[0] = command[4] & 0x7f;
        assert(bulb.shown_ == expected && "confirmed short group on must remember brightness, not group color");
        assert(unknown.shown_.empty() && "short on cannot invent an unknown color baseline");
        if (result == 0)
        {
            state.current_values.state = false;
            bulb.write_state(&state);
            state.current_values.state = true;
            bulb.write_state(&state);
            assert(decode_control(controller.queue_.back().data)[0] == 0x22 &&
                   "plain member off/on after confirmed short group on must stay short");
        }
    }
}

static void test_config_immediate_failure_retry()
{
    TestController controller;
    controller.set_repeat_count(1);
    int sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    const auto starts = test_start_advertise_calls;
    test_advertise_result = 1;
    controller.loop();
    assert(sent == 0 && controller.queue_.size() == 1 && "immediate config failure retains command");
    assert(test_start_advertise_calls == starts);
    const auto configs = test_advertisements.size();
    for (int i = 0; i < 10; i++) controller.loop();
    assert(test_advertisements.size() == configs && "config retries are paced");
    test_now += 1000;
    controller.loop();
    assert(test_advertisements.size() == configs + 1 && controller.queue_.size() == 1 && sent == 0);
    test_advertise_result = ESP_OK;
    controller.loop();
    assert(test_start_advertise_calls == starts);
    test_now += 1000;
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && sent == 1);

    // A permanently rejected payload must exhaust the same three-attempt budget
    // as rejected starts, including provisional repeats, without starving light 2.
    for (int repeat : {1, 3})
    {
        TestController capped;
        capped.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        capped.set_repeat_count(repeat);
        int dropped_sent = 0;
        capped.queueCommand(1, capped.single_control(1, {0xff}), [&] { ++dropped_sent; });
        capped.queueCommand(2, capped.single_control(2, {0xff}));
        test_advertise_result = 1;
        for (int attempt = 0; attempt < 3; ++attempt)
        {
            capped.loop();
            test_now += 250;
        }
        assert(capped.queue_.size() == 1 && capped.queue_.front().light_id == 2 &&
               "raw-config rejections must drop the failed command and its repeats at the cap");
        test_advertise_result = ESP_OK;
        const auto later = drain_controls(capped);
        assert(later.size() == static_cast<size_t>(repeat) && later.front()[1] == 2 && dropped_sent == 0);
    }
}

static void test_config_async_rejection_cap()
{
    for (bool start_first : {false, true})
    {
        TestController controller;
        controller.auto_raw_completion = false;
        controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        controller.set_repeat_count(3);
        int sent = 0;
        controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
        controller.queueCommand(2, controller.single_control(2, {0xff}));
        // Mix synchronous raw, synchronous start, and asynchronous raw failures.
        test_advertise_result = 1;
        controller.loop();
        test_advertise_result = ESP_OK;
        test_now += 250;
        test_start_advertise_result = 1;
        controller.loop();
        esp_ble_gap_cb_param_t complete{};
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &complete);
        test_start_advertise_result = ESP_OK;
        test_now += 250;
        controller.loop();
        esp_ble_gap_cb_param_t raw{};
        raw.adv_data_raw_cmpl.status = 1;
        if (start_first)
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &complete);
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
        if (!start_first)
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &complete);
        assert(controller.queue_.size() == 1 && controller.queue_.front().light_id == 2 && sent == 0 &&
               "raw failures and start failures must share one rejection cap");
        controller.auto_raw_completion = true;
        const auto frames = drain_controls(controller);
        assert(frames.size() == 3 && frames.front()[1] == 2 && sent == 0);
    }
}

static void test_config_and_start_rejection_share_attempt()
{
    TestController controller;
    controller.auto_raw_completion = false;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.queueCommand(1, controller.single_control(1, {0xff}));
    controller.queueCommand(2, controller.single_control(2, {0xff}));
    test_start_advertise_result = 1;
    controller.loop();
    esp_ble_gap_cb_param_t raw{};
    raw.adv_data_raw_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
    assert(controller.queue_.front().start_rejections == 1 &&
           "two failed operations in one advertisement consume one attempt, not two");
    test_start_advertise_result = ESP_OK;
    test_advertise_result = 1;
    test_now += 250;
    controller.loop();
    assert(controller.queue_.front().light_id == 1 && controller.queue_.front().start_rejections == 2);
    test_now += 250;
    controller.loop();
    assert(controller.queue_.size() == 1 && controller.queue_.front().light_id == 2);
    test_advertise_result = ESP_OK;
    controller.auto_raw_completion = true;
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && frames.front()[1] == 2);
}

static void test_config_async_failure_no_sent()
{
    for (bool start_first : {false, true})
    {
        TestController controller;
        controller.auto_raw_completion = false;
        TestLight bulb(1);
        bulb.set_controller(&controller);
        light::LightState state;
        bulb.setup_state(&state);
        state.current_values.red = 0;
        bulb.write_state(&state);
        const auto before = bulb.shown_;
        state.current_values.state = true;
        state.current_values.red = 1;
        bulb.write_state(&state);
        assert(controller.queue_.size() == 1);
        int sent = 0;
        auto &cmd = controller.queue_.front();
        auto color_sent = cmd.on_sent;
        assert(color_sent);
        cmd.on_sent = [&] { ++sent; color_sent(); };
        controller.loop();
        esp_ble_gap_cb_param_t raw{};
        raw.adv_data_raw_cmpl.status = 1;
        esp_ble_gap_cb_param_t started{};
        if (start_first)
        {
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
            assert(sent == 0 && bulb.shown_ == before);
        }
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
        if (!start_first)
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        assert(sent == 0 && "rejected payload must not trigger on_sent");
        assert(bulb.shown_ == before && "rejected payload must not change sent-color cache");
        assert(controller.queue_.size() == 1 && "asynchronous config failure retains command");
        controller.auto_raw_completion = true;
        const auto frames = drain_controls(controller);
        assert(frames.size() == 1 && sent == 1 && bulb.shown_ != before);
    }
}

static void test_start_rejection_missing_raw_completion()
{
    const auto saved_now = test_now;
    test_now = UINT32_MAX - 100; // exercise unsigned elapsed time across millis() wrap
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.auto_raw_completion = false;
    int dropped_sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++dropped_sent; });
    controller.queueCommand(2, controller.single_control(2, {0xff}));
    test_start_advertise_result = 1;
    const auto starts = test_start_advertise_calls;
    const auto stops = test_stop_advertising_calls;
    for (int attempt = 0; attempt < 3; ++attempt)
    {
        controller.loop();
        assert(test_start_advertise_calls == starts + attempt + 1);
        test_now += 999;
        controller.loop();
        assert(test_start_advertise_calls == starts + attempt + 1 && "wait must allow a late raw completion");
        test_now += 1;
        controller.loop();
        assert(!controller.queue_.empty() &&
               (attempt < 2 ? controller.queue_.front().light_id == 1 : controller.queue_.front().light_id == 2) &&
               "lost raw completion after synchronous start rejection must expire and obey the cap");
        // A completion arriving after expiry cannot run the old callback.
        esp_ble_gap_cb_param_t late{};
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &late);
        assert(dropped_sent == 0);
        test_now += 250;
    }
    assert(test_stop_advertising_calls == stops && "rejected start needs no stop event for recovery");
    test_start_advertise_result = ESP_OK;
    controller.auto_raw_completion = true;
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && frames.front()[1] == 2 && dropped_sent == 0);
    test_now = saved_now;
}

static void test_late_raw_completion_after_retry()
{
    for (int repeat : {1, 3})
    {
        TestController controller;
        controller.auto_raw_completion = false;
        controller.set_repeat_count(repeat);
        controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        int sent = 0;
        controller.queueCommand(1, controller.single_control(1, {0xff, 1, 2, 3, 0, 0}), [&] { ++sent; });
        controller.queueCommand(2, controller.single_control(2, {0xff}));
        const auto configs = test_advertisements.size();
        const auto starts = test_start_advertise_calls;

        // A: raw accepted, start synchronously rejected, raw completion delayed.
        test_start_advertise_result = 1;
        controller.loop();
        test_now += 1000;
        controller.loop();
        assert(controller.queue_.front().start_rejections == 1 && sent == 0);
        test_now += 249;
        controller.loop();
        assert(test_advertisements.size() == configs + 1 && "timeout retry must respect the backoff");
        test_now += 1;
        test_start_advertise_result = ESP_OK;
        controller.loop(); // B: raw and start requests accepted.
        assert(test_advertisements.size() == configs + 2 && test_start_advertise_calls == starts + 2);

        esp_ble_gap_cb_param_t old_raw{}, failed_raw{}, started{};
        failed_raw.adv_data_raw_cmpl.status = 1;
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &old_raw);
        controller.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &failed_raw);
        controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        assert(sent == 0 && "A's delayed raw success must not hide B's raw failure or confirm its color");
        assert(controller.queue_.front().light_id == 1 && controller.queue_.front().start_rejections == 2 &&
               "B's raw failure must consume exactly one more attempt under the shared cap");

        // Stop B normally, then reject C's raw request to exhaust the same cap.
        test_now += 250;
        controller.loop();
        test_now += 10;
        controller.loop();
        test_advertise_result = 1;
        controller.loop();
        assert(test_advertisements.size() == configs + 3 && test_start_advertise_calls == starts + 2);
        assert(controller.queue_.size() == 1 && controller.queue_.front().light_id == 2 &&
               "the cap must remove the failed command and provisional repeats, releasing the later light");
        test_advertise_result = ESP_OK;
        controller.auto_raw_completion = true;
        const auto frames = drain_controls(controller);
        assert(frames.size() == static_cast<size_t>(repeat) && frames.front()[1] == 2);
        assert(sent == 0 && controller.is_queue_empty());
    }
}

static void test_start_persistent_rejection()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    const auto first = controller.single_control(1, {0xff});
    const auto second = controller.single_control(2, {0xff});
    controller.queueCommand(1, first);
    controller.queueCommand(2, second);
    test_start_advertise_result = 1;
    const auto starts = test_start_advertise_calls;
    const auto configs = test_advertisements.size();
    for (int i = 0; i < 100; i++)
    {
        controller.loop();
        test_now += 10;
    }
    test_start_advertise_result = ESP_OK;
    assert(test_start_advertise_calls - starts <= 4 && "start rejections must be paced at 250ms or slower");
    unsigned first_attempts = 0, second_attempts = 0;
    for (size_t i = configs; i < test_advertisements.size(); i++)
    {
        const auto &ad = test_advertisements[i];
        const std::vector<uint8_t> payload(ad.begin() + 7, ad.end());
        first_attempts += payload == first;
        second_attempts += payload == second;
    }
    assert(first_attempts > 0 && first_attempts <= 4 && second_attempts > 0 &&
           "persistent rejection must give the later command a start attempt");
}

static void test_start_single_rejection_paced_recovery()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    int sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    test_start_advertise_result = 1;
    const auto starts = test_start_advertise_calls;
    controller.loop();
    test_start_advertise_result = ESP_OK;
    test_now += 10;
    controller.loop();
    assert(test_start_advertise_calls == starts + 1 && sent == 0 && "single rejected start must back off");
    test_now += 250;
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && frames[0][1] == 1 && sent == 1 && "retry sends exactly once");
}

static void test_group_scene_preeffect_drop_drops_scene()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_repeat_count(1);
    assert(controller.send_group_scene(1, false, 50, {0x22}, {1, 2}));
    assert(controller.queue_.size() == 2);
    const auto on = controller.queue_[0].data;
    const auto scene = controller.queue_[1].data;
    const auto configs = test_advertisements.size();
    test_start_advertise_result = 1;
    for (int i = 0; i < 3; i++) {
        controller.loop();
        test_now += 250;
    }
    test_start_advertise_result = ESP_OK;
    assert(controller.queue_.empty() && "dropped group pre-effect must also drop its scene");
    for (size_t i = configs; i < test_advertisements.size(); i++) {
        const auto &ad = test_advertisements[i];
        assert(std::vector<uint8_t>(ad.begin() + 7, ad.end()) == on);
    }
    controller.queueCommand(3, controller.single_control(3, {0xff}));
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && frames[0][1] == 3 && controller.queue_.empty());
    for (size_t i = configs; i < test_advertisements.size(); i++) {
        const auto &ad = test_advertisements[i];
        assert(std::vector<uint8_t>(ad.begin() + 7, ad.end()) != scene);
    }
}

static void test_start_mixed_failures_accumulate()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_repeat_count(1);
    int sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    test_start_advertise_result = 1;
    for (int i = 0; i < 2; i++) {
        controller.loop();
        test_now += 250;
    }
    assert(controller.queue_.size() == 1);
    test_start_advertise_result = ESP_OK;
    controller.loop();
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(controller.queue_.empty() && sent == 0 &&
           "raw and all start failures must consume the same three-attempt budget");
}

static void test_start_failure_retry()
{
    for (int repeat : {1, 2})
    {
        TestController controller;
        controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        controller.set_repeat_count(repeat);
        int sent = 0;
        controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
        test_start_advertise_result = 1;
        controller.loop();
        test_start_advertise_result = ESP_OK;
        assert(controller.queue_.size() == 1 && controller.queue_.front().sends_left == repeat);
        const auto frames = drain_controls(controller);
        assert(frames.size() == static_cast<size_t>(repeat) && sent == repeat);
    }
}

static void test_async_start_failure_retry()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    int sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    controller.loop();
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(sent == 0 && controller.queue_.size() == 1);
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && sent == 1);
}

static void test_key_change_inflight_completion()
{
    for (bool reject : {false, true})
    {
        for (bool failure : {true, false})
        {
            test_preferences.clear();
            TestController controller;
            controller.set_preference_key(1);
            controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
            controller.setup();
            int sent = 0;
            const auto original = controller.single_control(1, {0xff});
            controller.queueCommand(1, original, [&] { ++sent; });
            const auto starts = test_start_advertise_calls;
            controller.loop();
            assert(test_start_advertise_calls == starts + 1);
            test_storage_ok = !reject;
            const bool applied = controller.apply_mesh_key("31323335");
            test_storage_ok = true;
            assert(applied == !reject);
            esp_ble_gap_cb_param_t complete{};
            complete.adv_start_cmpl.status = failure ? 1 : ESP_BT_STATUS_SUCCESS;
            controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &complete);
            if (!reject)
            {
                assert(sent == 0 && controller.queue_.empty());
                controller.loop();
                assert(test_start_advertise_calls == starts + 1);
            }
            else if (failure)
            {
                assert(sent == 0 && controller.queue_.size() == 1 && controller.queue_.front().data == original);
                controller.loop();
                assert(test_start_advertise_calls == starts + 2);
            }
            else
                assert(sent == 1);
        }
    }
}

static void test_failed_inflight_newer_wins()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    int old_sent = 0, new_sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++old_sent; });
    controller.loop();
    controller.queueCommand(1, controller.single_control(1, {0x00}), [&] { ++new_sent; });
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1 && frames[0][2] == 0 && old_sent == 0 && new_sent == 1);
}

static void test_async_repeat_and_group_supersession()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_repeat_count(2);
    int sent = 0;
    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    controller.loop();
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(controller.queue_.size() == 1 && controller.queue_.front().sends_left == 2);
    auto frames = drain_controls(controller);
    assert(frames.size() == 2 && sent == 2);

    controller.queueCommand(1, controller.single_control(1, {0xff}), [&] { ++sent; });
    controller.loop();
    controller.send_group(0, {0x00}, {1});
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    frames = drain_controls(controller);
    assert(frames.size() == 2 && frames[0][3] == 0 && frames[0][4] == 0 && sent == 2);
}

static void test_failed_command_capacity()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.set_max_queue_size(3);
    controller.queueCommand(1, controller.single_control(1, {0xff}));
    controller.loop();
    controller.queueCommand(2, controller.single_control(2, {0xff}));
    controller.queueCommand(3, controller.single_control(3, {0xff}));
    controller.queueCommand(4, controller.single_control(4, {0xff}));
    assert(controller.queue_.size() == 3);
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(controller.queue_.size() == 3);
    assert(controller.queue_[0].light_id == 2 && controller.queue_[1].light_id == 3 &&
           controller.queue_[2].light_id == 4);
}

static void test_failed_group_newer_member_single()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.send_group(1, {0xff}, {2, 3});
    controller.loop();
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    // A newer single to a group member does not supersede a failed in-flight group (the group
    // still applies to the other members): the group is retained ahead of it and both send in
    // chronological order.
    controller.queueCommand(2, controller.single_control(2, {0x80}));
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(controller.queue_.size() == 2 && controller.queue_[0].light_id != 2 &&
           controller.queue_[1].light_id == 2);
    const auto frames = drain_controls(controller);
    assert(frames.size() == 2 && frames[0][3] == 1 && frames[0][4] == 0xff &&
           frames[1][1] == 2 && frames[1][2] == 0x80);
}

static void test_scan_defers_control()
{
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    controller.tracker_ = &tracker;
    controller.discovery_.phase = DiscoveryPhase::DONE;
    // The deferral guard reads discovery_io_ directly; scanner transitions are covered by the scanner tests.
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    controller.queueCommand(1, controller.single_control(1, {0xff}));
    const auto calls = test_start_advertise_calls;
    controller.loop();
    assert(test_start_advertise_calls == calls && controller.queue_.size() == 1);
    controller.discovery_io_ = TestController::DiscoveryIO::REST;
    controller.discovery_io_started_ = test_now;
    const auto frames = drain_controls(controller);
    assert(frames.size() == 1);
}

static void begin_stop_test(TestController &c)
{
    test_stop_advertising_calls = 0;
    test_stop_advertising_result = ESP_OK;
    c.auto_stop_completion = false;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    c.queueCommand(1, c.single_control(1, {0xff}));
    c.loop();
    esp_ble_gap_cb_param_t started{};
    c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    test_now += 50;
    c.loop();
}

static void stop_complete(TestController &c, int status)
{
    esp_ble_gap_cb_param_t p{};
    p.adv_stop_cmpl.status = status;
    c.gap_event_handler(ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT, &p);
}

static void test_stop_failed_completion()
{
    TestController c;
    begin_stop_test(c);
    c.queueCommand(2, c.single_control(2, {0xff}));
    const auto starts = test_start_advertise_calls;
    stop_complete(c, 1);
    assert(c.adv_state_ != TestController::AdvertiseState::GAP && c.adv_state_ != TestController::AdvertiseState::IDLE);
    test_now += 250; c.loop();
    assert(test_stop_advertising_calls == 2 && test_start_advertise_calls == starts);
    stop_complete(c, 0);
    assert(c.adv_state_ == TestController::AdvertiseState::GAP);
    test_now += 10; c.loop(); c.loop();
    assert(test_start_advertise_calls == starts + 1);
    test_stop_advertising_result = ESP_OK; test_stop_advertising_calls = 0;
}

static void test_stop_missing_completion()
{
    TestController c;
    begin_stop_test(c);
    for (int i = 0; i < 500; i++) { test_now += 10; c.loop(); }
    assert(test_stop_advertising_calls == 21);
    stop_complete(c, 0);
    assert(c.adv_state_ == TestController::AdvertiseState::GAP);
    test_stop_advertising_result = ESP_OK; test_stop_advertising_calls = 0;
}

static void test_stop_immediate_failure()
{
    TestController c;
    test_stop_advertising_calls = 0; test_stop_advertising_result = ESP_OK;
    c.auto_stop_completion = false;
    c.queueCommand(1, c.single_control(1, {0xff})); c.loop();
    test_stop_advertising_result = 1;
    for (int i = 0; i < 205; i++) { test_now += 10; c.loop(); }
    assert(test_stop_advertising_calls == 9);
    assert(c.adv_state_ == TestController::AdvertiseState::ADVERTISING);
    test_stop_advertising_result = ESP_OK;
    test_now += 250; c.loop(); stop_complete(c, 0);
    assert(c.adv_state_ == TestController::AdvertiseState::GAP);
    test_stop_advertising_result = ESP_OK; test_stop_advertising_calls = 0;
}

static void test_stop_attempt_cap()
{
    TestController c;
    begin_stop_test(c);
    for (int i = 0; i < 24; i++) { stop_complete(c, 1); test_now += 250; c.loop(); }
    assert(test_stop_advertising_calls == 24 && c.adv_state_ == TestController::AdvertiseState::GAP);
    test_stop_advertising_result = ESP_OK; test_stop_advertising_calls = 0;
}

static void test_telemetry_scan_defers_to_inflight_control()
{
    test_stop_advertising_calls = 0;
    test_stop_advertising_result = ESP_OK;
    TestController c;
    esp32_ble_tracker::ESP32BLETracker tracker;
    prepare(c, tracker);
    c.set_repeat_count(1);
    c.discovery_.phase = DiscoveryPhase::DONE;
    c.discovery_stopped_ = false;
    c.discovery_.count = 1;
    c.discovery_.bulbs[0].light_id = 1;
    c.discovery_.bulbs[0].claimed = 1;
    c.discovery_io_ = TestController::DiscoveryIO::SEND;
    c.loop();
    assert(c.discovery_io_ == TestController::DiscoveryIO::REST);
    test_now += 9990;
    c.queueCommand(1, c.single_control(1, {0xff}));
    const auto started = test_now;
    c.loop();
    assert(c.adv_state_ == TestController::AdvertiseState::ADVERTISING);
    uint32_t first_stop = 0;
    bool overlap = false;
    for (int i = 0; i < 100 && tracker.starts == 0; i++) {
        test_now += 10;
        c.loop();
        tracker.tick(c);
        if (!first_stop && test_stop_advertising_calls) first_stop = test_now;
        if ((c.discovery_io_ == TestController::DiscoveryIO::SCAN ||
             c.discovery_io_ == TestController::DiscoveryIO::STOPPING) &&
            (c.adv_state_ == TestController::AdvertiseState::ADVERTISING ||
             c.adv_state_ == TestController::AdvertiseState::STOPPING)) overlap = true;
        // Continue past an incorrectly early scan to capture the actual stop request.
        if (tracker.starts && !first_stop) {
            for (int j = 0; j < 40 && !first_stop; j++) {
                test_now += 10; c.loop(); tracker.tick(c);
                if (test_stop_advertising_calls) first_stop = test_now;
            }
        }
    }
    assert(first_stop && first_stop - started == 50);
    assert(!overlap);
    assert(tracker.starts == 1 && c.discovery_io_ == TestController::DiscoveryIO::SCAN);
    assert(c.adv_state_ == TestController::AdvertiseState::IDLE && c.is_queue_empty());
    // Commands arriving during a legitimate scan wait for the scanner to finish.
    c.queueCommand(2, c.single_control(2, {0xff}));
    c.loop();
    assert(!c.is_queue_empty() && c.adv_state_ == TestController::AdvertiseState::IDLE);

    // A command already queued on the exact due tick wins over a new scan.
    TestController queued;
    esp32_ble_tracker::ESP32BLETracker queued_tracker;
    prepare(queued, queued_tracker);
    queued.set_repeat_count(1);
    queued.discovery_.phase = DiscoveryPhase::DONE;
    queued.discovery_stopped_ = false;
    queued.discovery_.count = 1;
    queued.discovery_.bulbs[0].light_id = 1;
    queued.discovery_.bulbs[0].claimed = 1;
    queued.discovery_io_ = TestController::DiscoveryIO::SEND;
    queued.loop();
    test_now += 10000;
    queued.queueCommand(1, queued.single_control(1, {0xff}));
    queued.loop();
    assert(queued_tracker.starts == 0 && queued.adv_state_ == TestController::AdvertiseState::ADVERTISING);
    test_stop_advertising_calls = 0;
    test_stop_advertising_result = ESP_OK;
}

static void test_fresh_done_keeps_passive_telemetry()
{
    test_preferences.clear();
    test_advertisements.clear();
    TestController c;
    esp32_ble_tracker::ESP32BLETracker tracker;
    prepare(c, tracker, 1);
    const std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                       0x2a, 0xa8, DEFAULT_ENCRYPT_KEY[0], DEFAULT_ENCRYPT_KEY[1],
                                       DEFAULT_ENCRYPT_KEY[2], DEFAULT_ENCRYPT_KEY[3]};
    round(c, tracker, factory);
    assert(c.discovery_.count == 1 && !c.discovery_.bulbs[0].claimed);
    round(c, tracker, state_heartbeat(c.mesh_key_, 1, 0xff));
    assert(c.discovery_.phase == DiscoveryPhase::DONE && c.discovery_.bulbs[0].claimed);
    // Allow the existing completion group command to drain before measuring telemetry.
    for (int i = 0; i < 1000 && (!c.is_queue_empty() || c.adv_state_ != TestController::AdvertiseState::IDLE); i++) {
        test_now += 10;
        c.loop();
        tracker.tick(c);
    }
    assert(c.is_queue_empty() && c.adv_state_ == TestController::AdvertiseState::IDLE);
    const auto scans_before = tracker.starts;
    const auto ads_before = test_advertisements.size();
    for (int i = 0; i < 6000; i++) {
        test_now += 10;
        c.loop();
        tracker.tick(c);
    }
    assert(tracker.starts - scans_before >= 3);
    assert(test_advertisements.size() == ads_before);
}

static void test_mixed_telemetry_matches_registered_lights()
{
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0), explicit_light(3);
    light::LightState slot_state, explicit_state;
    slot_state.output = &slot;
    explicit_state.output = &explicit_light;
    slot.setup_state(&slot_state);
    explicit_light.setup_state(&explicit_state);
    slot.set_controller(&controller);
    explicit_light.set_controller(&controller);
    slot.set_slot(1);
    slot.bind_slot(2);
    controller.register_light(&slot);
    controller.register_light(&explicit_light);
    controller.set_discovery(&tracker, 1, 30);
    controller.tracker_ = &tracker;
    controller.mesh_key_ = {0x31, 0x32, 0x33, 0x34};
    controller.discovery_.phase = DiscoveryPhase::DONE;
    const auto ads_before = test_advertisements.size();

    receive(controller, state_heartbeat(controller.mesh_key_, 5, 0xff));
    assert(!slot_state.current_values.is_on() && !explicit_state.current_values.is_on());
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);

    receive(controller, state_heartbeat(controller.mesh_key_, 2, 0xff));
    assert(slot_state.current_values.is_on() && !explicit_state.current_values.is_on());
    slot.write_state(&slot_state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);

    receive(controller, state_heartbeat(controller.mesh_key_, 3, 0xff));
    assert(slot_state.current_values.is_on() && explicit_state.current_values.is_on());
    explicit_light.write_state(&explicit_state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);
}

static void test_explicit_key_telemetry_matches_registered_lights()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    FastconLight first(2), second(3);
    light::LightState first_state, second_state;
    first_state.output = &first;
    second_state.output = &second;
    first.setup_state(&first_state);
    second.setup_state(&second_state);
    first.set_controller(&controller);
    second.set_controller(&controller);
    controller.register_light(&first);
    controller.register_light(&second);
    const auto ads_before = test_advertisements.size();

    receive(controller, state_heartbeat(controller.mesh_key_, 2, 0xff));
    assert(first_state.current_values.is_on() && !second_state.current_values.is_on());
    first.write_state(&first_state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);
    receive(controller, state_heartbeat(controller.mesh_key_, 3, 0xff));
    assert(first_state.current_values.is_on() && second_state.current_values.is_on());
    second.write_state(&second_state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);
    receive(controller, state_heartbeat(controller.mesh_key_, 5, 0x00));
    assert(first_state.current_values.is_on() && second_state.current_values.is_on());
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);
}

static void test_radio_off_preserves_dim_for_plain_on()
{
    TestController controller;
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    FastconLight bulb(2);
    light::LightState state;
    state.output = &bulb;
    bulb.setup_state(&state);
    bulb.set_controller(&controller);
    controller.register_light(&bulb);
    const float dim = 32.0f / 127.0f;
    const auto ads_before = test_advertisements.size();

    receive(controller, state_heartbeat(controller.mesh_key_, 2, 0xa0));
    assert(state.current_values.is_on());
    assert(state.current_values.get_brightness() == dim);
    bulb.write_state(&state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);
    receive(controller, state_heartbeat(controller.mesh_key_, 2, 0x00));
    assert(!state.current_values.is_on());
    assert(state.current_values.get_brightness() == dim);
    bulb.write_state(&state);
    assert(controller.is_queue_empty() && test_advertisements.size() == ads_before);

    // The native stub has no turn_on() or zero-to-full promotion. A state-only
    // call models the remembered brightness that the real plain turn-on uses.
    auto call = state.make_call();
    call.set_state(true);
    call.perform();
    assert(state.current_values.is_on());
    assert(state.current_values.get_brightness() == dim);
    assert(controller.get_light_data(state.current_values)[0] == 0xa0);
    bulb.write_state(&state);
    assert(controller.queue_.size() == 1 && controller.queue_.front().light_id == 2);
    const auto command = decode_control(controller.queue_.front().data);
    assert(command[0] == 0x22 && command[1] == 2 && command[2] == 0xa0);
}

static void test_on_air_state()
{
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight bulb(0);
    light::LightState state;
    state.output = &bulb;
    bulb.setup_state(&state);
    bulb.set_controller(&controller);
    bulb.set_slot(1);
    bulb.bind_slot(2);
    controller.register_light(&bulb);
    controller.set_discovery(&tracker, 4, 30);
    controller.tracker_ = &tracker;
    controller.mesh_key_ = {0x31, 0x32, 0x33, 0x34};
    controller.discovery_.phase = DiscoveryPhase::DONE;
    const auto frame = encode_discovery_command(5, 1, {0x22, 2, 0xff, 0, 0, 0, 0, 0}, controller.mesh_key_, controller.mesh_key_[3]);
    esp32_ble_tracker::ESPBTDevice device;
    device.mac = 0x112233445566;
    device.manufacturers.push_back({{0xfff0}, frame});
    assert(controller.parse_device(device));
    assert(state.current_values.is_on() && state.current_values.get_brightness() == 1.0f);
    bulb.write_state(&state);
    assert(controller.is_queue_empty());
    device.manufacturers[0].data = encode_discovery_command(5, 2, {0x22, 2, 0xbf, 0, 0, 0, 0, 0}, controller.mesh_key_, controller.mesh_key_[3]);
    assert(controller.parse_device(device));
    assert(state.current_values.get_brightness() < 1.0f);
    bulb.write_state(&state);
    assert(controller.is_queue_empty());
    const auto brightness = state.current_values.get_brightness();
    for (size_t offset : {size_t(0), size_t(3), size_t(23)}) {
        device.manufacturers[0].data = frame;
        device.manufacturers[0].data[offset] ^= 1;
        assert(!controller.parse_device(device));
        assert(state.current_values.get_brightness() == brightness);
    }
    device.manufacturers[0].data = frame;
    device.mac = 0xaabbccddeeff;
    assert(!controller.parse_device(device));
    assert(state.current_values.get_brightness() == brightness);
    assert(controller.is_queue_empty());
}

static void test_brmesh_advertisement_framing()
{
    test_advertisements.clear();
    TestController c;
    esp32_ble_tracker::ESP32BLETracker tracker;
    prepare(c, tracker);
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    c.queueCommand(1, c.single_control(1, {0x80}));
    c.loop();
    assert(test_adv_type == ADV_TYPE_IND);
    assert(!test_advertisements.empty());
    const auto &ad = test_advertisements.back();
    assert(ad.size() > 3 && ad[0] == 2 && ad[1] == ESP_BLE_AD_TYPE_FLAG && ad[2] == 0x1A);
}

static void test_color_brightness()
{
    TestController c;
    light::LightColorValues values;
    values.state = true;
    values.brightness = 0.5f;
    values.red = 1.0f;
    values.green = 0.0f;
    values.blue = 0.0f;
    values.color_brightness = 1.0f;
    const auto full = c.get_light_data(values);
    values.color_brightness = 0.25f;
    const auto quarter = c.get_light_data(values);
    values.color_brightness = 0.0f;
    const auto zero = c.get_light_data(values);
    values.color_brightness = 0.5f;
    const auto half = c.get_light_data(values);
    assert((full == std::vector<uint8_t>{0xc0, 0, 255, 0, 0, 0}));
    assert((quarter == std::vector<uint8_t>{0xc0, 0, 63, 0, 0, 0}));
    assert((zero == std::vector<uint8_t>{0xc0, 0, 0, 0, 0, 0}));
    assert((half == std::vector<uint8_t>{0xc0, 0, 127, 0, 0, 0}));
    assert(full[0] == half[0] && full[2] != half[2]);
}

static void test_color_brightness_non_rgb()
{
    TestController c;
    light::LightColorValues values;
    values.state = true;
    values.brightness = 0.5f;
    values.color_brightness = 0.0f;
    values.mode = static_cast<light::ColorMode>(0);
    assert((c.get_light_data(values) == std::vector<uint8_t>{0x80}));
    values.mode = light::ColorMode::COLD_WARM_WHITE;
    values.warm_white = 0.5f;
    values.cold_white = 1.0f;
    assert((c.get_light_data(values) == std::vector<uint8_t>{0xc0, 0, 0, 0, 127, 255}));
}

static void test_short_and_group_on_bytes()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    light::LightColorValues values;
    values.state = true;
    values.brightness = 0.5f;
    values.mode = static_cast<light::ColorMode>(0);
    const auto short_on = c.get_light_data(values);
    assert(short_on.size() == 1 && short_on[0] == 0x80);
    assert(c.send_group_scene(1, false, 50, {0x22}, {1, 2}));
    const auto frames = drain_controls(c);
    assert(!frames.empty() && frames.front()[3] == 1 && frames.front()[4] == 0x80);
}

static void test_done_telemetry_failure_keeps_heartbeats()
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(1);
    light::LightState state;
    slot.set_slot(1);
    slot.setup_state(&state);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    prepare(controller, tracker, 4);
    assert(controller.apply_mesh_key("31323334"));
    controller.discovery_.phase = DiscoveryPhase::DONE;
    controller.discovery_stopped_ = false;
    controller.discovery_.count = 1;
    controller.discovery_.bulbs[0].light_id = 1;
    controller.discovery_.bulbs[0].claimed = 1;
    // apply_mesh_key() rebound an empty discovery record; restore the slot mapping
    slot.bind_slot(1);
    controller.discovery_io_ = TestController::DiscoveryIO::SEND;
    controller.loop();
    test_now += 10000;
    controller.loop();
    assert(controller.discovery_io_ == TestController::DiscoveryIO::SCAN);
    tracker.tick(controller);
    receive(controller, state_heartbeat(controller.mesh_key_, 1, 0xff));
    assert(state.current_values.is_on());
    test_now += 200;
    controller.loop();
    tracker.tick(controller);
    controller.loop();
    assert(controller.discovery_io_ == TestController::DiscoveryIO::REST);

    test_now += 10000;
    controller.loop();
    assert(controller.discovery_io_ == TestController::DiscoveryIO::SCAN);
    tracker.fail_start = true;
    tracker.tick(controller);
    tracker.fail_start = false;
    controller.loop();
    assert(controller.discovery_io_ == TestController::DiscoveryIO::STOPPING);
    tracker.tick(controller);
    controller.loop();
    assert(controller.discovery_io_ == TestController::DiscoveryIO::REST);

    for (int burst = 0; burst < 3; burst++)
    {
        test_now += 10000;
        controller.loop();
        assert(controller.discovery_io_ == TestController::DiscoveryIO::SCAN);
        tracker.tick(controller);
        if (burst == 2)
        {
            receive(controller, state_heartbeat(controller.mesh_key_, 1, 0));
            assert(!state.current_values.is_on());
            assert(!controller.discovery_failed_);
        }
        test_now += 200;
        controller.loop();
        tracker.tick(controller);
        controller.loop();
        assert(controller.discovery_io_ == TestController::DiscoveryIO::REST);
    }
}

static void test_lowest_ids_in_one_scan(const std::array<uint8_t, 4> &order)
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight first(0), second(0);
    first.set_slot(1); second.set_slot(2);
    first.set_controller(&controller); second.set_controller(&controller);
    controller.register_light(&first); controller.register_light(&second);
    prepare(controller, tracker, 2);
    assert(controller.apply_mesh_key("31323334"));
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    for (uint8_t id : order) receive(controller, heartbeat(controller.mesh_key_, id), id);
    controller.finish_discovery_round_();
    assert(controller.discovery_.phase == DiscoveryPhase::DONE);
    assert(first.get_light_id() == 1 && second.get_light_id() == 2 && "lowest addresses must win");
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    DiscoveryRecord saved{};
    assert(pref.load(&saved) && saved.count == 2 && saved.bulbs[0].light_id == 1 &&
           saved.bulbs[1].light_id == 2 && saved.bulbs[0].mac == 1 && saved.bulbs[1].mac == 2);
}

static void test_saved_full_slots_survive_enumeration()
{
    test_preferences.clear();
    DiscoveryRecord seeded{};
    seeded.key = {0x31, 0x32, 0x33, 0x34};
    seeded.key_known = 1;
    seeded.phase = DiscoveryPhase::ENUMERATE;
    seeded.count = 2;
    seeded.bulbs[0].light_id = 2; seeded.bulbs[0].claimed = 1;
    seeded.bulbs[1].light_id = 5; seeded.bulbs[1].claimed = 1;
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    assert(pref.save(&seeded));
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight first(0), second(0);
    first.set_slot(1); second.set_slot(2);
    first.set_controller(&controller); second.set_controller(&controller);
    controller.register_light(&first); controller.register_light(&second);
    prepare(controller, tracker, 2);
    assert(first.get_light_id() == 2 && second.get_light_id() == 5);
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    for (uint8_t id : {4, 3, 1, 2, 5}) receive(controller, heartbeat(controller.mesh_key_, id));
    controller.finish_discovery_round_();
    assert(controller.discovery_.phase == DiscoveryPhase::DONE);
    assert(first.get_light_id() == 2 && second.get_light_id() == 5);
    DiscoveryRecord saved{};
    assert(pref.load(&saved) && saved.bulbs[0].light_id == 2 && saved.bulbs[1].light_id == 5);
}

static void test_saved_slots_survive_enumeration()
{
    test_preferences.clear();
    DiscoveryRecord seeded{};
    seeded.key = {0x31, 0x32, 0x33, 0x34};
    seeded.key_known = 1;
    seeded.phase = DiscoveryPhase::ENUMERATE;
    seeded.count = 2;
    seeded.bulbs[0].light_id = 2; seeded.bulbs[0].claimed = 1;
    seeded.bulbs[1].light_id = 5; seeded.bulbs[1].claimed = 1;
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    assert(pref.save(&seeded));
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight first(0), second(0), third(0);
    first.set_slot(1); second.set_slot(2); third.set_slot(3);
    first.set_controller(&controller); second.set_controller(&controller); third.set_controller(&controller);
    controller.register_light(&first); controller.register_light(&second); controller.register_light(&third);
    prepare(controller, tracker, 3);
    assert(first.get_light_id() == 2 && second.get_light_id() == 5);
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    for (uint8_t id : {4, 2, 5, 1, 3}) receive(controller, heartbeat(controller.mesh_key_, id), id);
    controller.finish_discovery_round_();
    assert(controller.discovery_.phase == DiscoveryPhase::DONE);
    assert(first.get_light_id() == 2 && second.get_light_id() == 5);
    assert(third.get_light_id() == 1 && "new slot takes lowest observed unreserved address");
    DiscoveryRecord saved{};
    assert(pref.load(&saved) && saved.bulbs[0].light_id == 2 && saved.bulbs[1].light_id == 5 &&
           saved.bulbs[2].light_id == 1);
}

static void test_multiple_ids_in_one_scan()
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight first(0), second(0);
    first.set_slot(1);
    second.set_slot(2);
    first.set_controller(&controller);
    second.set_controller(&controller);
    controller.register_light(&first);
    controller.register_light(&second);
    prepare(controller, tracker);
    assert(controller.apply_mesh_key("31323334"));
    assert(controller.discovery_.phase == DiscoveryPhase::ENUMERATE);
    constexpr uint64_t mac1 = 0x112233445566ULL, mac2 = 0x998877665544ULL;
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(controller, heartbeat(controller.mesh_key_, 1), mac1);
    receive(controller, heartbeat(controller.mesh_key_, 2), mac2);
    receive(controller, heartbeat(controller.mesh_key_, 1), mac1);
    controller.finish_discovery_round_();
    assert(controller.discovery_.count == 2);
    assert(controller.discovery_.bulbs[0].light_id == 1 && controller.discovery_.bulbs[0].mac == mac1);
    assert(controller.discovery_.bulbs[1].light_id == 2 && controller.discovery_.bulbs[1].mac == mac2);
    assert(first.get_light_id() == 1 && second.get_light_id() == 2);
    for (int probe = 0; probe < 16; probe++) controller.finish_discovery_round_();
    assert(controller.discovery_.phase == DiscoveryPhase::DONE);
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    DiscoveryRecord saved{};
    assert(pref.load(&saved) && saved.phase == DiscoveryPhase::DONE && saved.count == 2);
    assert(saved.bulbs[0].claimed && saved.bulbs[0].light_id == 1 && saved.bulbs[0].mac == mac1);
    assert(saved.bulbs[1].claimed && saved.bulbs[1].light_id == 2 && saved.bulbs[1].mac == mac2);
}

static void test_recovery_wake_heartbeat_enumerates()
{
    test_preferences.clear();
    TestController c;
    esp32_ble_tracker::ESP32BLETracker tracker;
    prepare(c, tracker);
    c.discovery_.phase = DiscoveryPhase::RECOVERY;
    c.discovery_.candidate = 4;

    bool scanning = false;
    for (int step = 0; step < 400 && !scanning; step++) {
        test_now += 10;
        c.loop();
        tracker.tick(c);
        scanning = tracker.scanning;
    }
    assert(scanning && "WAKE scan did not start");
    receive(c, heartbeat(app_mesh_key(4), 2));

    bool completed = false;
    for (int step = 0; step < 400 && !completed; step++) {
        test_now += 10;
        c.loop();
        tracker.tick(c);
        completed = !tracker.scanning && c.discovery_io_ == TestController::DiscoveryIO::REST;
    }
    assert(completed && "WAKE scan did not complete");
    assert(c.discovery_.phase == DiscoveryPhase::ENUMERATE);
    assert(c.discovery_.key == app_mesh_key(4));
    assert(c.discovery_.candidate == 4);
}

static void test_discovery_exit_no_control_frames()
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight bulb(0);
    bulb.set_slot(1);
    bulb.set_controller(&controller);
    bulb.bind_slot(1);
    controller.register_light(&bulb);
    controller.set_preference_key(1);
    controller.set_discovery(&tracker, 4, 30);
    controller.discovery_.phase = DiscoveryPhase::DONE;
    controller.discovery_.count = 1;
    controller.discovery_.bulbs[0].claimed = 1;
    controller.discovery_.bulbs[0].light_id = 1;
    controller.discovery_.key = {0x31, 0x32, 0x33, 0x34};
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    light::LightState state;
    bulb.setup_state(&state);
    controller.finish_discovery_();
    assert(controller.queue_.empty());
    assert(!state.current_values.state);
}

static void test_discovery_exit_optin()
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight bulb(0);
    bulb.set_slot(1);
    bulb.set_controller(&controller);
    bulb.bind_slot(1);
    controller.register_light(&bulb);
    controller.set_preference_key(1);
    controller.set_discovery(&tracker, 4, 30, true);
    controller.discovery_.phase = DiscoveryPhase::DONE;
    controller.discovery_.count = 1;
    controller.discovery_.bulbs[0].claimed = 1;
    controller.discovery_.bulbs[0].light_id = 1;
    controller.discovery_.key = {0x31, 0x32, 0x33, 0x34};
    controller.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    light::LightState state;
    bulb.setup_state(&state);
    controller.finish_discovery_();
    assert(controller.queue_.size() == 1);
    const auto frame = decode_control(controller.queue_.front().data);
    assert(frame[3] == 0 && frame[4] == 0xff);
    assert(state.remote_values.is_on() && state.remote_values.get_brightness() == 1.0f);
}

static void test_rejected_key_preserves_factory_retry()
{
    const auto start = test_now;
    auto run = [start](bool reject) {
        test_now = start;
        test_preferences.clear();
        test_advertisements.clear();
        TestController controller;
        esp32_ble_tracker::ESP32BLETracker tracker;
        prepare(controller, tracker, 4, 120);
        const std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                           0x2a, 0xa8, DEFAULT_ENCRYPT_KEY[0], DEFAULT_ENCRYPT_KEY[1],
                                           DEFAULT_ENCRYPT_KEY[2], DEFAULT_ENCRYPT_KEY[3]};
        round(controller, tracker, factory);
        const auto previous = controller.discovery_;
        const auto key = controller.mesh_key_;
        assert(previous.phase == DiscoveryPhase::FACTORY && previous.count == 1 && !previous.bulbs[0].claimed);
        if (reject) {
            test_storage_ok = false;
            const bool applied = controller.apply_mesh_key("31323334");
            test_storage_ok = true;
            assert(!applied);
            assert(controller.mesh_key_ == key && controller.discovery_.key == previous.key);
            assert(controller.discovery_.phase == previous.phase && controller.discovery_.count == previous.count);
            assert(controller.discovery_.bulbs[0].did == previous.bulbs[0].did &&
                   controller.discovery_.bulbs[0].light_id == previous.bulbs[0].light_id &&
                   !controller.discovery_.bulbs[0].claimed);
        }
        test_advertisements.clear();
        for (int i = 0; i < 8; i++) round(controller, tracker);
        int set_keys = 0;
        for (const auto &ad : test_advertisements) {
            assert(ad.size() == 31);
            std::vector<uint8_t> rf(15, 0);
            rf.insert(rf.end(), ad.begin() + 7, ad.end());
            WhiteningContext ctx;
            whitening_init(0x25, ctx);
            whitening_encode(rf, ctx);
            rf[21] ^= DEFAULT_ENCRYPT_KEY[0];
            if (((rf[21] >> 4) & 7) == 2) set_keys++;
        }
        return set_keys;
    };
    const int control = run(false);
    const int rejected = run(true);
    assert(control == 2);
    assert(rejected == control);
}

static std::string discovery_entity_test_dir()
{
    const char *tmpdir = getenv("TMPDIR");
    std::string template_path = (tmpdir != nullptr && *tmpdir != '\0') ? tmpdir : "/tmp";
    if (template_path.back() != '/')
        template_path += '/';
    template_path += "fastcon-entity-XXXXXX";
    const char *dir = mkdtemp(&template_path[0]);
    assert(dir != nullptr);
    return std::string(dir);
}

static void test_discovery_entities_restore_clear_repair()
{
    const std::string dir = discovery_entity_test_dir();
    const std::string store = dir + "/entities.preferences";
    setenv("FASTCON_TEST_PREFERENCES", store.c_str(), 1);
    test_preferences.clear();
    test_advertisements.clear();

    // Restore a record: two claimed bulbs under a known synthetic key.
    DiscoveryRecord seeded;
    seeded.key = {0x31, 0x32, 0x33, 0x34};
    seeded.phase = DiscoveryPhase::DONE;
    seeded.count = 2;
    seeded.key_known = 1;
    seeded.bulbs[0].light_id = 1;
    seeded.bulbs[0].claimed = 1;
    seeded.bulbs[0].did = {0x11, 0x22, 0x33, 0x44, 0x55, 0x66};
    seeded.bulbs[0].mac = 0x112233445566;
    seeded.bulbs[1].light_id = 2;
    seeded.bulbs[1].claimed = 1;
    seeded.bulbs[1].did = {0x77, 0x88, 0x99, 0xaa, 0xbb, 0xcc};
    seeded.bulbs[1].mac = 0x778899aabbcc;
    global_preferences->make_preference<DiscoveryRecord>(1, true).save(&seeded);

    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0);
    slot.set_slot(1);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    prepare(controller, tracker, 2);
    assert(controller.ready() && controller.discovery_.count == 2);
    assert(slot.get_light_id() == 1); // slot bound to the restored bulb

    FastconMacSensor mac_sensor;
    FastconKeySensor key_sensor;
    FastconClearPairingButton clear_button;
    mac_sensor.set_controller(&controller);
    key_sensor.set_controller(&controller);
    clear_button.set_controller(&controller);
    controller.set_mac_sensor(&mac_sensor);
    controller.set_key_sensor(&key_sensor);

    // The slow polling fallback derives the restored state.
    mac_sensor.refresh();
    key_sensor.refresh();
    assert(mac_sensor.state == "1: 66:55:44:33:22:11 (claimed)\n2: cc:bb:aa:99:88:77 (claimed)");
    assert(key_sensor.state == "31323334");

    // The press clears the record and pushes the new state without any polling.
    clear_button.press();
    assert(controller.discovery_.count == 0 && controller.discovery_.key_known == 0 &&
           controller.discovery_.phase == DiscoveryPhase::FACTORY);
    assert(slot.get_light_id() == 0); // slot unbound; heartbeat adoption no-ops
    assert(mac_sensor.state.empty());
    assert(key_sensor.state == "unknown");

    // The cleared record is visible in the file-backed preference store.
    {
        std::ifstream in(store, std::ios::binary);
        uint32_t entries = 0;
        in.read(reinterpret_cast<char *>(&entries), sizeof(entries));
        bool cleared_record_found = false;
        for (uint32_t i = 0; i < entries; i++)
        {
            uint32_t key = 0, size = 0;
            in.read(reinterpret_cast<char *>(&key), sizeof(key));
            in.read(reinterpret_cast<char *>(&size), sizeof(size));
            std::vector<uint8_t> payload(size);
            in.read(reinterpret_cast<char *>(payload.data()), size);
            if (key != 1 || size != sizeof(DiscoveryRecord))
                continue;
            cleared_record_found = true;
            // DiscoveryRecord: version@0 key@4 configured_key@8 candidate@12 phase@14 count@15 key_known@16
            assert(payload[14] == 0 && payload[15] == 0 && payload[16] == 0);
        }
        assert(in && cleared_record_found);
    }

    // A factory identity is claimed again under the fresh key (full re-pair loop).
    const std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                        0x2a, 0xa8, DEFAULT_ENCRYPT_KEY[0], DEFAULT_ENCRYPT_KEY[1],
                                        DEFAULT_ENCRYPT_KEY[2], DEFAULT_ENCRYPT_KEY[3]};
    test_advertisements.clear();
    round(controller, tracker, factory);
    assert(controller.discovery_.count == 1 && controller.discovery_.bulbs[0].light_id == 1 &&
           !controller.discovery_.bulbs[0].claimed);
    assert(mac_sensor.state == "1: 70:e7:f2:72:70:e8 (pending)");
    round(controller, tracker, heartbeat(controller.mesh_key_, 1));
    // One claimed bulb with max_lights_ = 2 keeps the factory phase open until the
    // window expires; the claim itself is what re-pairing requires.
    assert(controller.discovery_.bulbs[0].claimed && controller.discovery_.key_known == 1 &&
           slot.get_light_id() == 1);
    assert(mac_sensor.state == "1: 70:e7:f2:72:70:e8 (claimed)");
    char expected_key[9];
    snprintf(expected_key, sizeof(expected_key), "%02x%02x%02x%02x", controller.mesh_key_[0],
             controller.mesh_key_[1], controller.mesh_key_[2], controller.mesh_key_[3]);
    assert(key_sensor.state == expected_key);

    unsetenv("FASTCON_TEST_PREFERENCES");
    test_preferences.clear();
    std::remove(store.c_str());
    rmdir(dir.c_str());
}

static void test_clear_pairing_keeps_runtime_override_key()
{
    test_preferences.clear();
    test_advertisements.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0);
    slot.set_slot(1);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    prepare(controller, tracker, 2);
    const std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                        0x2a, 0xa8, DEFAULT_ENCRYPT_KEY[0], DEFAULT_ENCRYPT_KEY[1],
                                        DEFAULT_ENCRYPT_KEY[2], DEFAULT_ENCRYPT_KEY[3]};
    round(controller, tracker, factory);
    round(controller, tracker, heartbeat(controller.mesh_key_, 1));
    assert(controller.discovery_.count == 1 && controller.discovery_.bulbs[0].claimed &&
           controller.discovery_.key_known == 1);

    // A configured key becomes the runtime override.
    const std::array<uint8_t, 4> configured{0x31, 0x32, 0x33, 0x34};
    assert(controller.apply_mesh_key("31323334"));
    assert(controller.discovery_.runtime_override == 1 && controller.discovery_.key_known == 1 &&
           controller.discovery_.phase == DiscoveryPhase::ENUMERATE);

    FastconMacSensor mac_sensor;
    FastconKeySensor key_sensor;
    FastconClearPairingButton clear_button;
    mac_sensor.set_controller(&controller);
    key_sensor.set_controller(&controller);
    clear_button.set_controller(&controller);
    controller.set_mac_sensor(&mac_sensor);
    controller.set_key_sensor(&key_sensor);
    mac_sensor.refresh();
    key_sensor.refresh();
    assert(mac_sensor.state.empty()); // apply_mesh_key already cleared the bulbs
    assert(key_sensor.state == "31323334");

    // The clear keeps the configured key and re-enumerates under it.
    clear_button.press();
    assert(controller.discovery_.count == 0 && controller.discovery_.candidate == 0);
    assert(controller.discovery_.key == configured);
    assert(controller.discovery_.key_known == 1 && controller.discovery_.runtime_override == 1);
    assert(controller.discovery_.phase == DiscoveryPhase::ENUMERATE);
    assert(controller.mesh_key_ == configured);
    assert(mac_sensor.state.empty());
    assert(key_sensor.state == "31323334"); // key unchanged: no state churn

    // Re-enumeration under the kept key re-claims the bulb.
    test_advertisements.clear();
    round(controller, tracker, heartbeat(configured, 1));
    assert(controller.discovery_.count == 1 && controller.discovery_.bulbs[0].claimed &&
           slot.get_light_id() == 1);
    assert(controller.discovery_.key == configured && controller.mesh_key_ == configured);
    assert(mac_sensor.state == "1: identity unknown (claimed)");
    assert(key_sensor.state == "31323334");
}

// Read the file, not the preference stub's in-memory map, to model a restart.
static void issue41_reload_store(const std::string &path)
{
    test_preferences.clear();
    std::ifstream in(path, std::ios::binary);
    uint32_t count = 0;
    assert(in.read(reinterpret_cast<char *>(&count), sizeof(count)));
    for (uint32_t i = 0; i < count; i++) {
        uint32_t key = 0, size = 0;
        assert(in.read(reinterpret_cast<char *>(&key), sizeof(key)));
        assert(in.read(reinterpret_cast<char *>(&size), sizeof(size)));
        std::vector<uint8_t> bytes(size);
        assert(in.read(reinterpret_cast<char *>(bytes.data()), size));
        test_preferences[key] = bytes;
    }
}

static void test_issue41(const std::string &check)
{
    const std::string dir = sequence_test_dir();
    const std::string path = dir + "/issue41.preferences";
    setenv("FASTCON_TEST_PREFERENCES", path.c_str(), 1);
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0);
    light::LightState state;
    slot.set_slot(1);
    slot.setup_state(&state);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    prepare(controller, tracker, 1);
    assert(controller.apply_mesh_key("31323334"));
    controller.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(controller, heartbeat(controller.mesh_key_, 1));
    test_fail_done_save = check != "pinned";
    controller.finish_discovery_round_();
    test_fail_done_save = false;
    assert(controller.discovery_.phase == DiscoveryPhase::DONE && slot.get_light_id() == 1);
    issue41_reload_store(path);
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    DiscoveryRecord saved{};
    assert(pref.load(&saved) && saved.count == 1 && saved.bulbs[0].claimed);
    if (check == "pinned") {
        // The successful terminal save changes only the phase byte.
        assert(test_before_done_save.size() == sizeof(saved));
        assert(test_before_done_save[14] == static_cast<uint8_t>(DiscoveryPhase::ENUMERATE));
        test_before_done_save[14] = static_cast<uint8_t>(DiscoveryPhase::DONE);
        assert(std::memcmp(&saved, test_before_done_save.data(), sizeof(saved)) == 0);
        std::remove(path.c_str());
        rmdir(dir.c_str());
        unsetenv("FASTCON_TEST_PREFERENCES");
        return;
    }
    assert(saved.phase == DiscoveryPhase::ENUMERATE && controller.discovery_failed_);
    test_advertisements.clear();
    for (int i = 0; i < 6000; i++) {
        test_now += 10;
        controller.loop();
        tracker.tick(controller);
    }
    assert(test_advertisements.empty() && "no re-enumeration traffic after claim");
    assert(pref.load(&saved));
    if (check == "phase" || check == "all")
        assert(saved.phase == DiscoveryPhase::DONE && "final DONE must be persisted");
    if (check == "failure" || check == "all")
        assert(!controller.discovery_failed_ && "persistence recovery must clear failure");
    if (check == "telemetry" || check == "all") {
        receive(controller, state_heartbeat(controller.mesh_key_, 1, 0xff));
        assert(state.current_values.is_on() && "recovered receive gate must adopt telemetry");
    }
    issue41_reload_store(path);
    TestController reboot;
    esp32_ble_tracker::ESP32BLETracker reboot_tracker;
    FastconLight restored(0);
    restored.set_slot(1);
    restored.set_controller(&reboot);
    reboot.register_light(&restored);
    prepare(reboot, reboot_tracker, 1);
    if (check == "reboot" || check == "all") {
        assert(reboot.discovery_.phase == DiscoveryPhase::DONE && "reboot must restore DONE");
        assert(restored.get_light_id() == 1);
        test_advertisements.clear();
        for (int i = 0; i < 6000; i++) {
            test_now += 10;
            reboot.loop();
            reboot_tracker.tick(reboot);
        }
        assert(test_advertisements.empty() && "reboot must not re-enumerate");
    }
    std::remove(path.c_str());
    rmdir(dir.c_str());
    unsetenv("FASTCON_TEST_PREFERENCES");
}

static void test_slot_linked_transitions()
{
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0);
    slot.set_slot(1);
    binary_sensor::BinarySensor linked;
    slot.set_linked_sensor(&linked);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    prepare(controller, tracker, 1);
    slot.setup();
    assert(!slot.is_linked() && !linked.state && !linked.published.empty());
    controller.discovery_.count = 1;
    controller.discovery_.bulbs[0].light_id = 1;
    controller.confirm_bulb_(0);
    assert(slot.is_linked() && linked.state);
    controller.clear_pairing();
    assert(!slot.is_linked() && !linked.state);
    controller.discovery_.count = 1;
    controller.discovery_.bulbs[0].light_id = 1;
    controller.confirm_bulb_(0);
    assert(slot.is_linked() && linked.state);
    assert(controller.apply_mesh_key("31323334"));
    assert(!slot.is_linked() && !linked.state);
    assert(linked.published.size() >= 5);
}

int main(int argc, char **argv)
{
    if (argc == 1) {
        test_slot_linked_transitions();
        test_sequence_reboot(argv[0]);
        test_sequence_save_failure(argv[0]);
        test_sequence_invalid_store();
        test_sequence_block_exhaustion();
        test_brmesh_advertisement_framing();
        test_short_and_group_on_bytes();
        test_discovery_entities_restore_clear_repair();
        test_clear_pairing_keeps_runtime_override_key();
    }
    if (argc > 1) {
        const std::string which(argv[1]);
        if (which == "slot-linked") test_slot_linked_transitions();
        else if (which == "issue41-phase") test_issue41("phase");
        else if (which == "issue41-failure") test_issue41("failure");
        else if (which == "issue41-telemetry") test_issue41("telemetry");
        else if (which == "issue41-reboot") test_issue41("reboot");
        else if (which == "issue41-pinned") test_issue41("pinned");
        else if (which == "color-brightness") test_color_brightness();
        else if (which == "color-brightness-non-rgb") test_color_brightness_non_rgb();
        else if (which == "issue37-first") test_lowest_ids_in_one_scan({4, 3, 1, 2});
        else if (which == "issue37-second") test_lowest_ids_in_one_scan({2, 4, 1, 3});
        else if (which == "issue37-restored") test_saved_slots_survive_enumeration();
        else if (which == "issue37-pinned") test_saved_full_slots_survive_enumeration();
        else if (which == "mixed-telemetry") test_mixed_telemetry_matches_registered_lights();
        else if (which == "explicit-key-telemetry") test_explicit_key_telemetry_matches_registered_lights();
        else if (which == "radio-off-preserves-dim") test_radio_off_preserves_dim_for_plain_on();
        else if (which == "group-preeffect-drop") test_group_scene_preeffect_drop_drops_scene();
        else if (which == "start-mixed") test_start_mixed_failures_accumulate();
        else if (which == "start-persistent") test_start_persistent_rejection();
        else if (which == "start-missing-raw") test_start_rejection_missing_raw_completion();
        else if (which == "late-raw-retry") test_late_raw_completion_after_retry();
        else if (which == "start-single") test_start_single_rejection_paced_recovery();
        else if (which == "config-immediate") test_config_immediate_failure_retry();
        else if (which == "config-async") test_config_async_failure_no_sent();
        else if (which == "config-cap") test_config_async_rejection_cap();
        else if (which == "config-start-shared") test_config_and_start_rejection_share_attempt();
        else if (which == "color-scope") test_color_in_flight_scope();
        else if (which == "color-scope-members") test_color_scope_keeps_send_members();
        else if (which == "short-group-brightness") test_short_group_on_remembers_brightness();
        else if (which == "sequence-phase2") test_sequence_reboot_phase2();
        else if (which == "sequence-save-failure") test_sequence_save_failure_phase2();
        else if (which == "done-failure") test_done_telemetry_failure_keeps_heartbeats();
        else if (which == "multi-id") test_multiple_ids_in_one_scan();
        else if (which == "on-air") test_on_air_state();
        else if (which == "fresh-telemetry") test_fresh_done_keeps_passive_telemetry();
        else if (which == "telemetry") test_telemetry_scan_defers_to_inflight_control();
        else if (which == "failed") test_stop_failed_completion();
        else if (which == "missing") test_stop_missing_completion();
        else if (which == "immediate") test_stop_immediate_failure();
        else if (which == "cap") test_stop_attempt_cap();
        else if (which == "wake-heartbeat") test_recovery_wake_heartbeat_enumerates();
        else if (which == "rejected-key-retry") test_rejected_key_preserves_factory_retry();
        else if (which == "exit-state-off") test_discovery_exit_no_control_frames();
        else if (which == "exit-state-on") test_discovery_exit_optin();
        else return 2;
        return 0;
    }
    test_issue41("all");
    test_issue41("pinned");
    test_color_brightness();
    test_color_brightness_non_rgb();
    test_lowest_ids_in_one_scan({4, 3, 1, 2});
    test_lowest_ids_in_one_scan({2, 4, 1, 3});
    test_saved_slots_survive_enumeration();
    test_saved_full_slots_survive_enumeration();
    test_mixed_telemetry_matches_registered_lights();
    test_explicit_key_telemetry_matches_registered_lights();
    test_radio_off_preserves_dim_for_plain_on();
    test_color_in_flight_scope();
    test_color_scope_keeps_send_members();
    test_short_group_on_remembers_brightness();
    test_config_immediate_failure_retry();
    test_config_async_failure_no_sent();
    test_config_async_rejection_cap();
    test_config_and_start_rejection_share_attempt();
    test_done_telemetry_failure_keeps_heartbeats();
    test_multiple_ids_in_one_scan();
    test_on_air_state();
    test_fresh_done_keeps_passive_telemetry();
    test_telemetry_scan_defers_to_inflight_control();
    test_stop_failed_completion();
    test_stop_missing_completion();
    test_stop_immediate_failure();
    test_stop_attempt_cap();
    test_recovery_wake_heartbeat_enumerates();
    test_rejected_key_preserves_factory_retry();
    test_discovery_exit_no_control_frames();
    test_discovery_exit_optin();
    test_start_rejection_missing_raw_completion();
    test_late_raw_completion_after_retry();
    test_start_persistent_rejection();
    test_start_single_rejection_paced_recovery();
    test_group_scene_preeffect_drop_drops_scene();
    test_start_mixed_failures_accumulate();
    test_start_failure_retry();
    test_async_start_failure_retry();
    test_key_change_inflight_completion();
    test_failed_inflight_newer_wins();
    test_async_repeat_and_group_supersession();
    test_failed_command_capacity();
    test_failed_group_newer_member_single();
    test_scan_defers_control();
    test_group_replacement_order();
    test_numbered_group_replacement_order();
    test_replaced_repeats_and_single_light();
    test_replaced_color_write();
    test_restored_slot_conflicts_with_explicit_light();
    test_advertisements.clear();
    test_preferences.clear();
    TestController waiting;
    esp32_ble_tracker::ESP32BLETracker waiting_tracker;
    prepare(waiting, waiting_tracker);
    esp32_ble::test_ble.active = false;
    test_now += 10000;
    waiting.loop();
    assert(test_advertisements.empty() && waiting_tracker.starts == 0);
    esp32_ble::test_ble.active = true;
    test_preferences.clear();
    TestController controller;
    esp32_ble_tracker::ESP32BLETracker tracker;
    FastconLight slot(0), explicit_light(1);
    slot.set_slot(1);
    slot.set_controller(&controller);
    controller.register_light(&slot);
    controller.register_light(&explicit_light);
    prepare(controller, tracker, 1);
    assert(!controller.ready() && slot.get_light_id() == 0 && slot.warning);
    const auto key = controller.mesh_key_;
    std::vector<uint8_t> factory{0x4e, 1, 2, 3, 0xe8, 0x70, 0x72, 0xf2, 0xe7, 0x70,
                                 0x2a, 0xa8, 0x5e, 0x36, 0x7b, 0xc4};
    round(controller, tracker, factory);
    assert(controller.discovery_.count == 1);
    assert(controller.discovery_.bulbs[0].light_id == 2); // explicit address is never stolen
    assert(!controller.discovery_.bulbs[0].claimed && slot.get_light_id() == 0);
    DiscoveryRecord saved;
    auto pref = global_preferences->make_preference<DiscoveryRecord>(1, true);
    assert(pref.load(&saved) && saved.key == key && saved.bulbs[0].light_id == 2);
    round(controller, tracker, heartbeat(key, 2));
    assert(controller.ready() && slot.get_light_id() == 2 && !slot.warning);
    assert(controller.discovery_.bulbs[0].claimed);
    assert(test_advertisements.front()[3] == 27);
    for (const auto &advertisement : test_advertisements)
        assert(advertisement.size() == 31);

    // Steady-state control, including the final group ON, uses complete ADs too.
    for (int step = 0; step < 20; step++) {
        test_now += 10;
        controller.loop();
    }
    assert(test_advertisements.back()[3] + 4u == test_advertisements.back().size());
    const auto before_control = test_advertisements.size();
    controller.queueCommand(2, controller.single_control(2, {0xff}));
    for (int step = 0; step < 20; step++) {
        test_now += 10;
        controller.loop();
    }
    assert(test_advertisements.size() == before_control + 1);
    assert(test_advertisements.back()[3] == 27);

    // A legacy controller in a discovery-enabled build keeps its historical AD.
    TestController legacy;
    legacy.set_mesh_key(key);
    legacy.setup();
    legacy.queueCommand(1, legacy.single_control(1, {0xff}));
    legacy.loop();
    assert(test_advertisements.back()[3] == 26);

    TestController restored;
    esp32_ble_tracker::ESP32BLETracker restored_tracker;
    prepare(restored, restored_tracker, 1);
    assert(restored.ready() && restored.mesh_key_ == key);
    restored.loop();
    assert(restored_tracker.starts == 0 && restored.is_queue_empty());

    // Saving an unconfirmed SET_KEY is sufficient to recover after power loss.
    restored.discovery_.phase = DiscoveryPhase::FACTORY;
    restored.discovery_.bulbs[0].claimed = 0;
    assert(restored.save_discovery_());
    TestController pending;
    esp32_ble_tracker::ESP32BLETracker pending_tracker;
    prepare(pending, pending_tracker, 4, 120);
    assert(pending.mesh_key_ == key && pending.discovery_.count == 1);
    assert(!pending.discovery_.bulbs[0].claimed && !pending.mesh_key_confirmed_);
    // A late duplicate cannot renew the original deadline.
    pending.loop(); // Initialize the radio deadline before advancing simulated time.
    test_now += 119000;
    round(pending, pending_tracker, factory);
    test_now += 2000;
    pending.loop();
    assert(pending.discovery_stopped_ && !pending.discovery_.bulbs[0].claimed);

    // Partial factory confirmation remains resumable after timeout and reboot.
    test_preferences.clear();
    TestController partial;
    esp32_ble_tracker::ESP32BLETracker partial_tracker;
    prepare(partial, partial_tracker, 2);
    partial.set_discovery(&partial_tracker, 2, 1);
    auto second_factory = factory;
    second_factory[4]++;
    partial.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(partial, factory);
    receive(partial, second_factory);
    receive(partial, heartbeat(partial.mesh_key_, 1));
    const auto confirmed = partial.discovery_.bulbs[0];
    test_now += 2000;
    partial.finish_discovery_round_();
    assert(pref.load(&saved) && saved.phase == DiscoveryPhase::FACTORY);
    assert(saved.bulbs[0].claimed && !saved.bulbs[1].claimed);
    assert(partial.ready());
    partial.discovery_io_ = TestController::DiscoveryIO::REST;
    for (int step = 0; step < 100; step++) { test_now += 10; partial.loop(); }
    assert(partial_tracker.starts == 0); // bounded stop, not continuous retries
    TestController partial_reboot;
    esp32_ble_tracker::ESP32BLETracker partial_reboot_tracker;
    prepare(partial_reboot, partial_reboot_tracker, 2);
    assert(partial_reboot.discovery_.phase == DiscoveryPhase::FACTORY);
    assert(partial_reboot.mesh_key_ == partial.mesh_key_);
    // Even a factory identity for a confirmed bulb must never trigger SET_KEY.
    partial_reboot.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(partial_reboot, factory);
    partial_reboot.discovery_io_ = TestController::DiscoveryIO::SEND;
    for (int step = 0; step < 4; step++) {
        partial_reboot.clear_queue();
        partial_reboot.send_discovery_round_();
        const auto &packet = partial_reboot.queue_.front().data;
        std::vector<uint8_t> rf(15, 0);
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        assert((((rf[21] ^ DEFAULT_ENCRYPT_KEY[0]) >> 4) & 7) != 2);
    }
    partial_reboot.clear_queue();
    round(partial_reboot, partial_reboot_tracker, heartbeat(partial.mesh_key_, 2));
    assert(partial_reboot.ready() && partial_reboot.discovery_.phase == DiscoveryPhase::DONE);
    assert(partial_reboot.discovery_.bulbs[1].claimed);
    assert(partial_reboot.discovery_.bulbs[0].did == confirmed.did);
    assert(partial_reboot.discovery_.bulbs[0].light_id == confirmed.light_id);
    assert(partial_reboot.discovery_.bulbs[0].claimed == confirmed.claimed);

    // A resumed enumeration must not duplicate previously confirmed addresses.
    pending.discovery_.phase = DiscoveryPhase::ENUMERATE;
    pending.discovery_.count = 1;
    pending.discovery_.bulbs[0].light_id = 1;
    pending.discovery_.bulbs[0].claimed = 1;
    pending.probe_id_ = 1;
    pending.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(pending, heartbeat(key, 1));
    assert(pending.discovery_.count == 1);

    // Only one queued command per recovery candidate, even with repeat_count: 5.
    pending.clear_queue();
    pending.set_repeat_count(5);
    pending.discovery_.count = 0;
    pending.discovery_.phase = DiscoveryPhase::RECOVERY;
    pending.discovery_.candidate = 1;
    pending.send_discovery_round_();
    assert(pending.queue_.size() == 1 && pending.queue_[0].sends_left == 1);
    pending.clear_queue();
    for (int i = 0; i < 49; i++) pending.finish_discovery_round_();
    assert(pending.discovery_.candidate == 50);
    assert(pref.load(&saved) && saved.candidate == 50);
    pending.discovery_.candidate = 9999;
    pending.finish_discovery_round_();
    assert(pending.discovery_.phase == DiscoveryPhase::FAILED);
    assert(!pending.ready());

    // An exhausted checkpoint must never wrap around to key 0000 on reboot.
    pending.discovery_.phase = DiscoveryPhase::RECOVERY;
    pending.discovery_.candidate = 10000;
    assert(pending.save_discovery_());
    TestController exhausted;
    esp32_ble_tracker::ESP32BLETracker exhausted_tracker;
    prepare(exhausted, exhausted_tracker);
    assert(exhausted.discovery_.phase == DiscoveryPhase::FAILED);

    assert(!exhausted.apply_mesh_key("invalid!"));
    assert(exhausted.apply_mesh_key("31323334"));
    assert(exhausted.mesh_key_ == app_mesh_key(1234));
    assert(exhausted.discovery_.phase == DiscoveryPhase::ENUMERATE);
    assert(pref.load(&saved) && saved.runtime_override && saved.key == app_mesh_key(1234));

    // Replacing a key during a scan must restart at ID 1, not finish an old round.
    exhausted.discovery_io_ = TestController::DiscoveryIO::SCAN;
    assert(exhausted.apply_mesh_key("31323334"));
    exhausted.on_scan_end();
    exhausted.loop();
    exhausted.loop();
    assert(exhausted.probe_id_ == 1);

    test_storage_ok = false;
    assert(!exhausted.apply_mesh_key("31323335"));
    assert(exhausted.mesh_key_ == app_mesh_key(1234));
    test_storage_ok = true;

    // Flashing a new explicit key must win over an older runtime override.
    TestController reflashed;
    reflashed.set_mesh_key(app_mesh_key(5678));
    reflashed.set_preference_key(1);
    reflashed.setup();
    assert(reflashed.mesh_key_ == app_mesh_key(5678));

    // A radio API failure is not a tested key: do not skip it silently.
    TestController radio_failure;
    esp32_ble_tracker::ESP32BLETracker failure_tracker;
    prepare(radio_failure, failure_tracker);
    radio_failure.discovery_.phase = DiscoveryPhase::RECOVERY;
    radio_failure.discovery_.candidate = 100;
    radio_failure.discovery_io_ = TestController::DiscoveryIO::SEND;
    test_advertise_result = 1;
    for (int i = 0; i < 100; i++) {
        test_now += 10;
        radio_failure.loop();
        if (radio_failure.discovery_io_ == TestController::DiscoveryIO::STOPPING) radio_failure.on_scan_end();
    }
    test_advertise_result = ESP_OK;
    assert(radio_failure.discovery_.candidate == 100 && radio_failure.discovery_failed_);

    // A rejected advertising stop has no completion callback: retain the candidate,
    // retry radio handoff after the normal FAILED backoff, then complete that round.
    test_preferences.clear();
    TestController advertising_stop_failure;
    esp32_ble_tracker::ESP32BLETracker advertising_stop_tracker;
    prepare(advertising_stop_failure, advertising_stop_tracker);
    advertising_stop_failure.discovery_.phase = DiscoveryPhase::RECOVERY;
    advertising_stop_failure.discovery_.candidate = 149;
    assert(advertising_stop_failure.save_discovery_());
    test_stop_advertising_result = 1;
    for (int step = 0; step < 1000 && !advertising_stop_failure.discovery_failed_; step++) {
        test_now += 10;
        advertising_stop_failure.loop();
        advertising_stop_tracker.tick(advertising_stop_failure);
    }
    assert(advertising_stop_failure.discovery_failed_);
    assert(advertising_stop_failure.discovery_.candidate == 149);
    test_stop_advertising_result = ESP_OK;
    for (int step = 0; step < 15000 && advertising_stop_failure.discovery_.candidate == 149; step++) {
        test_now += 10;
        advertising_stop_failure.loop();
        advertising_stop_tracker.tick(advertising_stop_failure);
    }
    assert(advertising_stop_failure.discovery_.candidate == 150);

    // Async scan failures are cleanup callbacks, not completed listen windows.
    for (bool fail_start : {true, false}) {
        test_preferences.clear();
        TestController scanner_failure;
        esp32_ble_tracker::ESP32BLETracker scanner_failure_tracker;
        prepare(scanner_failure, scanner_failure_tracker);
        scanner_failure.discovery_.phase = DiscoveryPhase::RECOVERY;
        scanner_failure.discovery_.candidate = 149; // next value would checkpoint
        assert(scanner_failure.save_discovery_());
        scanner_failure_tracker.fail_start = fail_start;
        scanner_failure_tracker.fail_stop = !fail_start;
        for (int step = 0; step < 500; step++) {
            test_now += 10;
            scanner_failure.loop();
            scanner_failure_tracker.tick(scanner_failure);
        }
        assert(scanner_failure_tracker.starts == 1);
        assert(scanner_failure.discovery_.candidate == 149 && scanner_failure.discovery_failed_);
        assert(pref.load(&saved) && saved.candidate == 149);
        TestController scanner_reboot;
        esp32_ble_tracker::ESP32BLETracker scanner_reboot_tracker;
        prepare(scanner_reboot, scanner_reboot_tracker);
        assert(scanner_reboot.discovery_.candidate == 149);
        round(scanner_reboot, scanner_reboot_tracker);
        assert(scanner_reboot.discovery_.candidate == 150);
    }

    // Repeated failures retain both in-memory and persisted identities and candidate.
    test_preferences.clear();
    TestController retrying;
    esp32_ble_tracker::ESP32BLETracker retry_tracker;
    prepare(retrying, retry_tracker);
    retrying.discovery_.phase = DiscoveryPhase::RECOVERY;
    retrying.discovery_.candidate = 149;
    retrying.discovery_.count = 2;
    retrying.discovery_.bulbs[0].did = {1, 2, 3, 4, 5, 6};
    retrying.discovery_.bulbs[0].light_id = 1;
    retrying.discovery_.bulbs[0].claimed = 1;
    retrying.discovery_.bulbs[1].did = {6, 5, 4, 3, 2, 1};
    retrying.discovery_.bulbs[1].light_id = 2;
    const auto retry_key = retrying.mesh_key_;
    assert(retrying.save_discovery_());
    retry_tracker.fail_start = true;
    for (int step = 0; step < 12000; step++) {
        test_now += 10;
        retrying.loop();
        retry_tracker.tick(retrying);
        assert(retrying.discovery_.candidate == 149);
    }
    assert(retry_tracker.starts >= 10);
    assert(retrying.mesh_key_ == retry_key && retrying.discovery_.count == 2);
    assert(pref.load(&saved) && saved.candidate == 149 && saved.count == 2);
    assert(saved.bulbs[0].did == retrying.discovery_.bulbs[0].did && saved.bulbs[0].claimed);
    assert(saved.bulbs[1].did == retrying.discovery_.bulbs[1].did && !saved.bulbs[1].claimed);

    // The factory deadline is wall-clock time even when all scan starts fail.
    test_preferences.clear();
    TestController timeout_failure;
    esp32_ble_tracker::ESP32BLETracker timeout_tracker;
    prepare(timeout_failure, timeout_tracker);
    timeout_failure.set_discovery(&timeout_tracker, 4, 1);
    timeout_tracker.fail_start = true;
    const auto timeout_start = test_now;
    while (test_now - timeout_start < 1000) {
        test_now += 10;
        timeout_failure.loop();
        timeout_tracker.tick(timeout_failure);
    }
    assert(timeout_failure.discovery_.phase == DiscoveryPhase::FACTORY);
    test_now += 10;
    timeout_failure.loop();
    timeout_tracker.tick(timeout_failure);
    assert(timeout_failure.discovery_.phase == DiscoveryPhase::RECOVERY);
    timeout_tracker.fail_start = false;
    for (int step = 0; step < 2000 && timeout_failure.discovery_.candidate == 0; step++) {
        test_now += 10;
        timeout_failure.loop();
        timeout_tracker.tick(timeout_failure);
    }
    assert(timeout_failure.discovery_.candidate > 0);

    // Expiring in the middle of a valid factory scan must not consume key 0.
    test_preferences.clear();
    TestController crossing;
    esp32_ble_tracker::ESP32BLETracker crossing_tracker;
    prepare(crossing, crossing_tracker);
    crossing.set_discovery(&crossing_tracker, 4, 1);
    while (!crossing_tracker.scanning) {
        test_now += 10;
        crossing.loop();
        crossing_tracker.tick(crossing);
    }
    test_now += 1000;
    crossing.loop();
    crossing_tracker.tick(crossing);
    assert(crossing.discovery_.phase == DiscoveryPhase::RECOVERY);
    for (int step = 0; step < 50; step++) {
        test_now += 10;
        crossing.loop();
        crossing_tracker.tick(crossing);
        if (crossing.discovery_io_ == TestController::DiscoveryIO::REST) break;
    }
    assert(crossing.discovery_.candidate == 0);

    // A pending identity at the deadline stays pending, including on scanner failure.
    test_preferences.clear();
    TestController pending_timeout;
    esp32_ble_tracker::ESP32BLETracker pending_timeout_tracker;
    prepare(pending_timeout, pending_timeout_tracker);
    pending_timeout.set_discovery(&pending_timeout_tracker, 4, 1);
    pending_timeout.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(pending_timeout, factory);
    pending_timeout.discovery_io_ = TestController::DiscoveryIO::SEND;
    pending_timeout_tracker.fail_start = true;
    for (int step = 0; step < 2500; step++) {
        test_now += 10;
        pending_timeout.loop();
        pending_timeout_tracker.tick(pending_timeout);
    }
    assert(pending_timeout.discovery_.phase == DiscoveryPhase::FACTORY);
    assert(pending_timeout.discovery_.count == 1 && !pending_timeout.discovery_.bulbs[0].claimed);
    assert(pref.load(&saved) && saved.phase == DiscoveryPhase::FACTORY && saved.count == 1);
    assert(pending_timeout_tracker.starts == 1 && !pending_timeout.ready());

    // One failed scan must not prevent later factory onboarding.
    test_preferences.clear();
    TestController transient;
    esp32_ble_tracker::ESP32BLETracker transient_tracker;
    prepare(transient, transient_tracker, 1);
    transient.set_discovery(&transient_tracker, 1, 30);
    transient_tracker.fail_start = true;
    while (!transient.discovery_failed_) {
        test_now += 10;
        transient.loop();
        transient_tracker.tick(transient);
    }
    transient_tracker.fail_start = false;
    for (int step = 0; step < 2000 && transient.discovery_.count == 0; step++) {
        test_now += 10;
        transient.loop();
        transient_tracker.tick(transient);
        if (transient_tracker.scanning) receive(transient, factory);
    }
    assert(transient.discovery_.count == 1);
    round(transient, transient_tracker, heartbeat(transient.mesh_key_, 1));
    assert(transient.ready() && transient.discovery_.bulbs[0].claimed);

    // The listen window starts on confirmed scan-start, not the scan request.
    test_preferences.clear();
    TestController delayed_scan;
    esp32_ble_tracker::ESP32BLETracker delayed_tracker;
    prepare(delayed_scan, delayed_tracker);
    delayed_scan.discovery_.phase = DiscoveryPhase::RECOVERY;
    delayed_scan.discovery_.candidate = 101;
    delayed_tracker.start_delay_ms = 300;
    round(delayed_scan, delayed_tracker);
    assert(delayed_scan.discovery_.candidate == 102 && !delayed_scan.discovery_failed_);
    assert(test_now - delayed_tracker.requested_at >= 500);

    // An early scan-end cannot become a full listen window during later cleanup.
    test_preferences.clear();
    TestController short_scan;
    esp32_ble_tracker::ESP32BLETracker short_tracker;
    prepare(short_scan, short_tracker);
    short_scan.discovery_.phase = DiscoveryPhase::RECOVERY;
    short_scan.discovery_.candidate = 101;
    while (!short_tracker.scanning) {
        test_now += 10;
        short_scan.loop();
        short_tracker.tick(short_scan);
    }
    test_now += 20;
    short_tracker.scanning = false;
    short_scan.on_scan_end();
    test_now += 1000; // application loop stalled after the early end callback
    for (int step = 0; step < 10; step++) {
        short_scan.loop();
        short_tracker.tick(short_scan);
        test_now += 10;
    }
    assert(short_scan.discovery_failed_ && short_scan.discovery_.candidate == 101);

    // Boot restoration bookkeeping is independent of transport readiness.
    test_preferences.clear();
    TestController light_boot;
    esp32_ble_tracker::ESP32BLETracker light_boot_tracker;
    prepare(light_boot, light_boot_tracker);
    FastconLight boot_group(0), boot_single(1);
    boot_group.set_group_id(0);
    boot_group.set_controller(&light_boot);
    boot_single.set_controller(&light_boot);
    light::LightState group_state, single_state;
    group_state.output = &boot_group;
    single_state.output = &boot_single;
    boot_group.setup_state(&group_state);
    boot_single.setup_state(&single_state);
    single_state.current_values.green = 0;
    single_state.current_values.blue = 0;
    boot_group.write_state(&group_state);
    boot_single.write_state(&single_state);
    assert(light_boot.is_queue_empty());
    light_boot.discovery_.phase = DiscoveryPhase::DONE;
    group_state.current_values.state = true;
    group_state.remote_values = group_state.current_values;
    boot_group.write_state(&group_state);
    assert(light_boot.get_queue_size() == 1); // the FIRST post-discovery request
    light_boot.clear_queue();
    single_state.current_values.state = true;
    single_state.current_values.red = 0;
    single_state.current_values.blue = 1;
    single_state.remote_values = single_state.current_values;
    boot_single.write_state(&single_state);
    assert(light_boot.get_queue_size() == 1);
    std::vector<uint8_t> single_rf(15, 0);
    const auto &single_packet = light_boot.queue_.front().data;
    single_rf.insert(single_rf.end(), single_packet.begin(), single_packet.end());
    WhiteningContext single_ctx;
    whitening_init(0x25, single_ctx);
    whitening_encode(single_rf, single_ctx);
    assert((single_rf[25] ^ light_boot.mesh_key_[0]) == 0x72); // new color, not short ON

    // Reserved addresses confirm the mesh key without consuming discovery slots.
    for (bool runtime_override : {false, true}) {
        test_preferences.clear();
        TestController reserved;
        esp32_ble_tracker::ESP32BLETracker reserved_tracker;
        FastconLight reserved_light(1), unbound_slot(0);
        reserved_light.set_controller(&reserved);
        unbound_slot.set_controller(&reserved);
        unbound_slot.set_slot(1);
        reserved.register_light(&reserved_light);
        reserved.register_light(&unbound_slot);
        prepare(reserved, reserved_tracker);
        light::LightState reserved_state;
        reserved_light.setup_state(&reserved_state);
        reserved_light.write_state(&reserved_state); // boot restoration during discovery
        const auto recovered_key = app_mesh_key(1234);
        if (runtime_override)
            assert(reserved.apply_mesh_key("31323334"));
        else {
            reserved.discovery_.phase = DiscoveryPhase::RECOVERY;
            reserved.discovery_.candidate = 1234;
            round(reserved, reserved_tracker, heartbeat(recovered_key, 1));
            assert(reserved.discovery_.phase == DiscoveryPhase::ENUMERATE);
        }
        for (int step = 0; step < 16; step++)
            round(reserved, reserved_tracker, heartbeat(recovered_key, 1));
        assert(reserved.discovery_.count == 0 && unbound_slot.get_light_id() == 0 && unbound_slot.warning);
        assert(reserved.discovery_.phase == DiscoveryPhase::DONE && reserved.ready());
        reserved.clear_queue();
        reserved_state.current_values.state = true;
        reserved_state.remote_values = reserved_state.current_values;
        reserved_light.write_state(&reserved_state);
        assert(reserved.get_queue_size() == 1); // explicit entities remain usable
        TestController reserved_reboot;
        esp32_ble_tracker::ESP32BLETracker reserved_reboot_tracker;
        prepare(reserved_reboot, reserved_reboot_tracker);
        assert(reserved_reboot.ready() && reserved_reboot.discovery_.count == 0);
        assert(reserved_reboot.mesh_key_ == recovered_key);
    }

    // A failed first confirmation rolls back the enumeration insertion, so a
    // later valid reply after storage recovery can claim and persist the slot.
    test_preferences.clear();
    TestController write_retry;
    esp32_ble_tracker::ESP32BLETracker write_retry_tracker;
    FastconLight write_retry_slot(0);
    write_retry_slot.set_slot(1);
    write_retry_slot.set_controller(&write_retry);
    write_retry.register_light(&write_retry_slot);
    prepare(write_retry, write_retry_tracker);
    assert(write_retry.apply_mesh_key("31323334"));
    const auto write_retry_key = write_retry.mesh_key_;
    write_retry.discovery_io_ = TestController::DiscoveryIO::SCAN;
    test_storage_ok = false;
    receive(write_retry, heartbeat(write_retry_key, 1));
    write_retry.finish_discovery_round_();
    assert(write_retry.discovery_failed_ && write_retry.discovery_.count == 0);
    test_storage_ok = true;
    // Model the controller's normal storage-recovery retry boundary.
    write_retry.discovery_failed_ = false;
    write_retry.failure_reported_ = false;
    write_retry.discovery_io_ = TestController::DiscoveryIO::SCAN;
    write_retry.send_discovery_round_(); // next round resets the per-round heartbeat guard
    receive(write_retry, heartbeat(write_retry_key, 1));
    receive(write_retry, heartbeat(write_retry_key, 1));
    write_retry.finish_discovery_round_();
    assert(write_retry.discovery_.count == 1 && write_retry.discovery_.bulbs[0].claimed);
    assert(write_retry_slot.get_light_id() == 1);
    assert(pref.load(&saved) && saved.count == 1 && saved.bulbs[0].claimed);
    for (int probe = 0; probe < 16; probe++) write_retry.finish_discovery_round_();
    assert(write_retry.ready());
    TestController write_retry_reboot;
    esp32_ble_tracker::ESP32BLETracker write_retry_reboot_tracker;
    FastconLight write_retry_reboot_slot(0);
    write_retry_reboot_slot.set_slot(1);
    write_retry_reboot_slot.set_controller(&write_retry_reboot);
    write_retry_reboot.register_light(&write_retry_reboot_slot);
    prepare(write_retry_reboot, write_retry_reboot_tracker);
    assert(write_retry_reboot.ready() && write_retry_reboot_slot.get_light_id() == 1);

    // A delayed ID-2 heartbeat during probe 1 must be retained and persisted;
    // finishing the remaining probes may not leave DONE with zero claimed slots.
    test_preferences.clear();
    TestController delayed_id;
    esp32_ble_tracker::ESP32BLETracker delayed_id_tracker;
    FastconLight delayed_slot(0);
    delayed_slot.set_slot(1);
    delayed_slot.set_controller(&delayed_id);
    delayed_id.register_light(&delayed_slot);
    prepare(delayed_id, delayed_id_tracker);
    assert(delayed_id.apply_mesh_key("31323334"));
    delayed_id.discovery_io_ = TestController::DiscoveryIO::SCAN;
    delayed_id.probe_id_ = 1;
    receive(delayed_id, heartbeat(delayed_id.mesh_key_, 2));
    delayed_id.finish_discovery_round_();
    assert(delayed_id.discovery_.count == 1 && delayed_id.discovery_.bulbs[0].light_id == 2);
    assert(delayed_id.discovery_.bulbs[0].claimed && delayed_slot.get_light_id() == 2);
    assert(pref.load(&saved) && saved.bulbs[0].light_id == 2 && saved.bulbs[0].claimed);
    for (int probe = 0; probe < 16; probe++) delayed_id.finish_discovery_round_();
    assert(delayed_id.discovery_.phase == DiscoveryPhase::DONE);
    assert(delayed_slot.get_light_id() == 2);
    TestController delayed_reboot;
    esp32_ble_tracker::ESP32BLETracker delayed_reboot_tracker;
    FastconLight delayed_reboot_slot(0);
    delayed_reboot_slot.set_slot(1);
    delayed_reboot_slot.set_controller(&delayed_reboot);
    delayed_reboot.register_light(&delayed_reboot_slot);
    prepare(delayed_reboot, delayed_reboot_tracker);
    assert(delayed_reboot.ready() && delayed_reboot_slot.get_light_id() == 2);

    // A bulb installs the first SET_KEY but drops its unsolicited confirmation.
    // It responds only to a command addressed to its assigned ID under that key.
    test_preferences.clear();
    test_advertisements.clear();
    TestController lost_confirmation;
    esp32_ble_tracker::ESP32BLETracker lost_tracker;
    FastconLight lost_slot(0);
    lost_slot.set_slot(1);
    lost_slot.set_controller(&lost_confirmation);
    lost_confirmation.register_light(&lost_slot);
    prepare(lost_confirmation, lost_tracker, 1, 30);
    const auto original_key = lost_confirmation.mesh_key_;
    bool identity_sent = false, installed = false, addressed = false;
    uint8_t assigned = 0;
    size_t ad_index = 0;
    const auto lost_start = test_now;
    for (int step = 0; step < 3000 && !lost_confirmation.ready(); step++) {
        test_now += 10;
        lost_confirmation.loop();
        lost_tracker.tick(lost_confirmation);
        while (ad_index < test_advertisements.size()) {
            const auto &ad = test_advertisements[ad_index++];
            assert(ad.size() == 31 && ad[3] == 27);
            std::vector<uint8_t> rf(15, 0);
            rf.insert(rf.end(), ad.begin() + 7, ad.end());
            WhiteningContext ctx;
            whitening_init(0x25, ctx);
            whitening_encode(rf, ctx);
            for (size_t i = 21; i < 25; i++) rf[i] ^= DEFAULT_ENCRYPT_KEY[i - 21];
            const auto type = (rf[21] >> 4) & 7;
            const auto &key = type == 2 ? DEFAULT_ENCRYPT_KEY : original_key;
            for (size_t i = 25; i < 37; i++) rf[i] ^= key[(i - 25) & 3];
            if (type == 2 && !installed) {
                assert(std::equal(rf.begin() + 25, rf.begin() + 31, factory.begin() + 4));
                assigned = rf[31];
                assert(assigned == 1 && rf[32] == 1);
                assert(std::equal(rf.begin() + 33, rf.begin() + 37, original_key.begin()));
                installed = true;
            } else if (type == 5 && installed && rf[25] == 0x22 && rf[26] == assigned &&
                       rf[23] == original_key[3]) {
                uint8_t checksum = 0;
                for (size_t i = 21; i < 37; i++) if (i != 24) checksum += rf[i];
                assert(checksum == rf[24]);
                addressed = true;
            }
        }
        if (lost_tracker.scanning) {
            if (!identity_sent) {
                receive(lost_confirmation, factory);
                identity_sent = true;
            } else if (addressed) {
                receive(lost_confirmation, heartbeat(original_key, assigned));
            }
        }
    }
    assert(test_now - lost_start < 30000);
    assert(installed && addressed && lost_confirmation.ready());
    assert(lost_confirmation.mesh_key_ == original_key && lost_slot.get_light_id() == assigned);
    assert(lost_confirmation.discovery_.bulbs[0].claimed);
    assert(pref.load(&saved) && saved.key == original_key && saved.bulbs[0].light_id == assigned && saved.bulbs[0].claimed);

    // A restored pending bulb identifies itself by its saved advertiser MAC but
    // reports a different number. Only a same-key heartbeat may schedule repair.
    test_preferences.clear();
    TestController repair_seed;
    esp32_ble_tracker::ESP32BLETracker repair_seed_tracker;
    prepare(repair_seed, repair_seed_tracker, 1, 120);
    repair_seed.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(repair_seed, factory, 0x112233445566ULL);
    const auto repair_key = repair_seed.mesh_key_;
    TestController repair;
    esp32_ble_tracker::ESP32BLETracker repair_tracker;
    FastconLight repair_slot(0);
    repair_slot.set_slot(1);
    repair_slot.set_controller(&repair);
    repair.register_light(&repair_slot);
    prepare(repair, repair_tracker, 1, 120);
    repair.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(repair, heartbeat(repair_key, 7), 0x998877665544ULL);
    receive(repair, heartbeat(app_mesh_key(1234), 7), 0x112233445566ULL);
    auto bad_repair_heartbeat = heartbeat(repair_key, 7);
    const uint8_t bad_safe = repair_key[3] == 0x55 ? 0x56 : 0x55;
    const uint8_t old_sum = bad_repair_heartbeat[3] ^ DEFAULT_ENCRYPT_KEY[3];
    bad_repair_heartbeat[2] ^= repair_key[3] ^ bad_safe;
    bad_repair_heartbeat[3] ^= old_sum ^ static_cast<uint8_t>(old_sum - repair_key[3] + bad_safe);
    receive(repair, bad_repair_heartbeat, 0x112233445566ULL);
    assert(!repair.repair_seen_[0]);
    for (int step = 0; step < 4; step++) {
        repair.clear_queue();
        repair.send_discovery_round_();
        std::vector<uint8_t> rf(15, 0);
        const auto &packet = repair.queue_.front().data;
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        assert((((rf[21] ^ DEFAULT_ENCRYPT_KEY[0]) >> 4) & 7) != 2);
    }
    receive(repair, heartbeat(repair_key, 7), 0x112233445566ULL);
    unsigned repair_count = 0, repair_probes = 0;
    for (int step = 0; step < 32; step++) {
        repair.clear_queue();
        repair.send_discovery_round_();
        std::vector<uint8_t> rf(15, 0);
        const auto &packet = repair.queue_.front().data;
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        const auto type = ((rf[21] ^ DEFAULT_ENCRYPT_KEY[0]) >> 4) & 7;
        if (type == 2) {
            repair_count++;
            assert((rf[23] ^ DEFAULT_ENCRYPT_KEY[2]) == repair_key[3]);
            for (size_t i = 25; i < 37; i++) rf[i] ^= repair_key[(i - 25) & 3];
            assert(std::equal(rf.begin() + 25, rf.begin() + 31, factory.begin() + 4));
            assert(rf[31] == 1 && rf[32] == 1);
            assert(std::equal(rf.begin() + 33, rf.begin() + 37, repair_key.begin()));
        } else if (type == 5) repair_probes++;
        receive(repair, heartbeat(repair_key, 7), 0x112233445566ULL);
    }
    assert(repair_count == 3 && repair_probes >= 3);
    receive(repair, heartbeat(repair_key, 1), 0x112233445566ULL);
    assert(repair.discovery_.bulbs[0].claimed && repair_slot.get_light_id() == 1);
    assert(pref.load(&saved) && saved.bulbs[0].claimed && saved.key == repair_key);

    // Shared advertiser MAC cannot attribute a heartbeat to either DID. Both
    // restored pending identities may be repaired, but each packet is DID-addressed
    // and each has its own retry budget.
    test_preferences.clear();
    TestController shared_seed;
    esp32_ble_tracker::ESP32BLETracker shared_seed_tracker;
    prepare(shared_seed, shared_seed_tracker, 2, 120);
    shared_seed.discovery_io_ = TestController::DiscoveryIO::SCAN;
    auto shared_second = factory;
    shared_second[4]++;
    constexpr uint64_t shared_mac = 0x112233445566ULL;
    receive(shared_seed, factory, shared_mac);
    receive(shared_seed, shared_second, shared_mac);
    const auto shared_saved = shared_seed.discovery_;
    FastconMacSensor shared_sensor;
    shared_sensor.set_controller(&shared_seed);
    shared_sensor.refresh();
    assert(shared_sensor.state == "1: 70:e7:f2:72:70:e8 (pending)\n2: 70:e7:f2:72:70:e9 (pending)");
    assert(shared_saved.count == 2 && shared_saved.bulbs[0].light_id == 1 &&
           shared_saved.bulbs[1].light_id == 2);
    TestController shared_repair;
    esp32_ble_tracker::ESP32BLETracker shared_repair_tracker;
    prepare(shared_repair, shared_repair_tracker, 2, 120);
    shared_repair.loop(); // initialize the factory timeout
    shared_repair.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(shared_repair, heartbeat(shared_saved.key, 7), shared_mac);
    assert(shared_repair.repair_seen_[0] && shared_repair.repair_seen_[1]);
    unsigned attempts[2] = {}, probes_after_budget[2] = {};
    for (int step = 0; step < 64; step++) {
        shared_repair.clear_queue();
        shared_repair.send_discovery_round_();
        assert(shared_repair.queue_.size() == 1);
        std::vector<uint8_t> rf(15, 0);
        const auto &packet = shared_repair.queue_.front().data;
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        for (size_t i = 21; i < 25; i++) rf[i] ^= DEFAULT_ENCRYPT_KEY[i - 21];
        const auto type = (rf[21] >> 4) & 7;
        if (type == 2 || type == 5) {
            for (size_t i = 25; i < 37; i++) rf[i] ^= shared_saved.key[(i - 25) & 3];
            if (type == 2) {
                const auto id = rf[31];
                assert(id >= 1 && id <= 2 && rf[32] == 1 && rf[23] == shared_saved.key[3]);
                assert(std::equal(rf.begin() + 25, rf.begin() + 31, shared_saved.bulbs[id - 1].did.begin()));
                assert(std::equal(rf.begin() + 33, rf.begin() + 37, shared_saved.key.begin()));
                assert(++attempts[id - 1] <= 3);
            } else {
                assert(rf[25] == 0x22 && rf[26] >= 1 && rf[26] <= 2);
                if (attempts[rf[26] - 1] == 3) probes_after_budget[rf[26] - 1]++;
            }
        }
        receive(shared_repair, heartbeat(shared_saved.key, 7), shared_mac);
    }
    assert(attempts[0] == 3 && attempts[1] == 3);
    assert(shared_repair.repair_attempts_[0] == 3 && shared_repair.repair_attempts_[1] == 3);
    assert(probes_after_budget[0] > 0 && probes_after_budget[1] > 0);
    assert(shared_repair.mesh_key_ == shared_saved.key && shared_repair.discovery_.count == 2);
    for (int i = 0; i < 2; i++) {
        const auto &bulb = shared_repair.discovery_.bulbs[i];
        assert(!bulb.claimed && bulb.did == shared_saved.bulbs[i].did &&
               bulb.light_id == shared_saved.bulbs[i].light_id && bulb.mac == shared_mac);
    }
    shared_repair.clear_queue();
    shared_repair.discovery_io_ = TestController::DiscoveryIO::REST;
    test_now += 121000;
    shared_repair.loop();
    assert(shared_repair.discovery_stopped_);
    assert(pref.load(&saved) && saved.count == 2 && !saved.bulbs[0].claimed && !saved.bulbs[1].claimed);

    // A differently addressed confirmation changes status, not the saved DID;
    // both identities and statuses survive the next controller restart.
    global_preferences->make_preference<DiscoveryRecord>(1, true).save(&shared_saved);
    TestController shared_confirmed;
    esp32_ble_tracker::ESP32BLETracker confirmed_tracker;
    prepare(shared_confirmed, confirmed_tracker, 2, 120);
    shared_confirmed.discovery_io_ = TestController::DiscoveryIO::SCAN;
    receive(shared_confirmed, heartbeat(shared_saved.key, 1), 0x998877665544ULL);
    assert(shared_confirmed.discovery_.bulbs[0].claimed && shared_confirmed.discovery_.bulbs[0].mac == 0x998877665544ULL);
    shared_sensor.set_controller(&shared_confirmed);
    shared_sensor.refresh();
    assert(shared_sensor.state == "1: 70:e7:f2:72:70:e8 (claimed)\n2: 70:e7:f2:72:70:e9 (pending)");
    TestController restored_shared;
    esp32_ble_tracker::ESP32BLETracker restored_shared_tracker;
    prepare(restored_shared, restored_shared_tracker, 2, 120);
    shared_sensor.set_controller(&restored_shared);
    shared_sensor.refresh();
    assert(shared_sensor.state == "1: 70:e7:f2:72:70:e8 (claimed)\n2: 70:e7:f2:72:70:e9 (pending)");

    // Duplicate factory identities cannot extend the timeout; pending key and
    // identity remain persisted and radio rounds stop at expiry.
    test_preferences.clear();
    TestController bounded;
    esp32_ble_tracker::ESP32BLETracker bounded_tracker;
    prepare(bounded, bounded_tracker, 1, 1);
    const auto bounded_key = bounded.mesh_key_;
    unsigned bounded_scans = 0;
    for (int step = 0; step < 1000 && !bounded.discovery_stopped_; step++) {
        test_now += 10;
        bounded.loop();
        bounded_tracker.tick(bounded);
        if (bounded_tracker.scanning) {
            bounded_scans++;
            receive(bounded, factory);
        }
        if (bounded.discovery_io_ == TestController::DiscoveryIO::STOPPING && !bounded_tracker.scanning)
            bounded.on_scan_end();
    }
    assert(bounded.discovery_stopped_);
    assert(bounded_tracker.starts < 20);
    assert(bounded.discovery_.phase == DiscoveryPhase::FACTORY && bounded.discovery_.count == 1);
    assert(bounded.discovery_.key == bounded_key && bounded.discovery_.bulbs[0].did[0] != 0);
    assert(pref.load(&saved) && saved.key == bounded_key && saved.count == 1 && !saved.bulbs[0].claimed);
    const auto scans_at_expiry = bounded_scans;
    for (int step = 0; step < 100; step++) {
        test_now += 10;
        bounded.loop();
        bounded_tracker.tick(bounded);
    }
    assert(bounded_scans == scans_at_expiry);

    // The primary four-bulb case: one controller key, four distinct identities
    // and four unique numbers, even if the advertiser address is reused/changes.
    test_preferences.clear();
    TestController four;
    esp32_ble_tracker::ESP32BLETracker four_tracker;
    std::array<FastconLight, 4> slots{FastconLight(0), FastconLight(0), FastconLight(0), FastconLight(0)};
    for (size_t i = 0; i < slots.size(); i++) {
        slots[i].set_slot(i + 1);
        slots[i].set_controller(&four);
        four.register_light(&slots[i]);
    }
    prepare(four, four_tracker);
    const auto shared_key = four.mesh_key_;
    four.discovery_.phase = DiscoveryPhase::RECOVERY;
    four.discovery_.candidate = 6000;
    four.discovery_io_ = TestController::DiscoveryIO::SCAN;
    for (uint8_t i = 0; i < 4; i++) {
        auto identity = factory;
        identity[4] += i;
        if (i % 2) identity.insert(identity.begin(), {0xf0, 0xff});
        receive(four, identity);
        receive(four, identity); // repeated identity never consumes another slot
    }
    assert(four.discovery_.phase == DiscoveryPhase::FACTORY); // boot window preempts brute force
    assert(four.discovery_.candidate == 6000 && four.mesh_key_ == shared_key);
    assert(four.discovery_.count == 4);
    unsigned keyed_ids = 0;
    for (int step = 0; step < 8; step++) {
        four.clear_queue();
        four.send_discovery_round_();
        assert(four.queue_.size() == 1);
        std::vector<uint8_t> rf(15, 0);
        const auto &packet = four.queue_.front().data;
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        for (size_t i = 21; i < 37; i++) rf[i] ^= DEFAULT_ENCRYPT_KEY[(i - 21) & 3];
        if (((rf[21] >> 4) & 7) != 2) continue;
        const uint8_t id = rf[31];
        assert(id >= 1 && id <= 4 && rf[32] == 1);
        assert(std::equal(rf.begin() + 25, rf.begin() + 31, four.discovery_.bulbs[id - 1].did.begin()));
        assert(std::equal(rf.begin() + 33, rf.begin() + 37, shared_key.begin()));
        keyed_ids |= 1 << (id - 1);
    }
    assert(keyed_ids == 0x0f); // per-bulb MAC + number, one shared new key
    // Each of four pending identities alternates independently; a global toggle
    // would starve some bulbs when round-robin cardinality is even.
    unsigned probed_ids = 0, retried_ids = 0;
    for (int step = 0; step < 16; step++) {
        four.clear_queue();
        four.send_discovery_round_();
        std::vector<uint8_t> rf(15, 0);
        const auto &packet = four.queue_.front().data;
        rf.insert(rf.end(), packet.begin(), packet.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        const auto type = ((rf[21] ^ DEFAULT_ENCRYPT_KEY[0]) >> 4) & 7;
        if (type == 2) {
            const auto id = rf[31] ^ DEFAULT_ENCRYPT_KEY[2];
            assert(id >= 1 && id <= 4);
            retried_ids |= 1 << (id - 1);
        } else if (type == 5) {
            assert((rf[25] ^ shared_key[0]) == 0x22);
            const auto id = rf[26] ^ shared_key[1];
            assert(id >= 1 && id <= 4);
            probed_ids |= 1 << (id - 1);
        }
    }
    assert(probed_ids == 0x0f && retried_ids == 0x0f);
    four.clear_queue();
    for (uint8_t i = 0; i < 4; i++) {
        assert(four.discovery_.bulbs[i].light_id == i + 1);
        receive(four, heartbeat(shared_key, i + 1), 100 + i);
    }
    four.finish_discovery_round_();
    assert(four.ready());
    for (uint8_t i = 0; i < 4; i++) assert(slots[i].get_light_id() == i + 1);

    // Drive four-bulb onboarding only through timed loop(), advertisements and
    // scanner callbacks. Simulated bulbs install a key only after real SET_KEY.
    test_preferences.clear();
    test_advertisements.clear();
    TestController timed;
    esp32_ble_tracker::ESP32BLETracker timed_tracker;
    std::array<FastconLight, 4> timed_slots{FastconLight(0), FastconLight(0), FastconLight(0), FastconLight(0)};
    for (uint8_t i = 0; i < 4; i++) {
        timed_slots[i].set_slot(i + 1);
        timed_slots[i].set_controller(&timed);
        timed.register_light(&timed_slots[i]);
    }
    FastconLight timed_group(0);
    timed_group.set_group_id(0);
    timed_group.set_controller(&timed);
    light::LightState timed_group_state;
    timed_group.setup_state(&timed_group_state);
    prepare(timed, timed_tracker);
    timed.set_discovery(&timed_tracker, 4, 30);
    timed_group.write_state(&timed_group_state);
    std::array<unsigned, 4> set_keys{};
    std::array<uint8_t, 4> assigned_ids{};
    bool wake_seen = false;
    size_t processed_ads = 0;
    const auto onboarding_started = test_now;
    for (int step = 0; step < 5000 && !timed.ready(); step++) {
        test_now += 10;
        timed.loop();
        timed_tracker.tick(timed);
        while (processed_ads < test_advertisements.size()) {
            const auto &ad = test_advertisements[processed_ads++];
            assert(ad.size() == 31 && ad[3] == 27);
            std::vector<uint8_t> rf(15, 0);
            rf.insert(rf.end(), ad.begin() + 7, ad.end());
            WhiteningContext ctx;
            whitening_init(0x25, ctx);
            whitening_encode(rf, ctx);
            for (size_t i = 21; i < 37; i++) rf[i] ^= DEFAULT_ENCRYPT_KEY[(i - 21) & 3];
            const uint8_t type = (rf[21] >> 4) & 7;
            if (type == 0) wake_seen = true;
            if (type != 2) continue;
            const uint8_t bulb = rf[25] - factory[4];
            assert(bulb < 4 && wake_seen && set_keys[bulb]++ == 0);
            assigned_ids[bulb] = rf[31];
            assert(assigned_ids[bulb] == bulb + 1 && rf[32] == 1);
            assert(std::equal(rf.begin() + 33, rf.begin() + 37, timed.mesh_key_.begin()));
        }
        if (timed_tracker.scanning) {
            for (uint8_t i = 0; i < 4; i++) {
                if (set_keys[i]) receive(timed, heartbeat(timed.mesh_key_, assigned_ids[i]), 100 + i);
                else if (wake_seen) {
                    auto identity = factory;
                    identity[4] += i;
                    receive(timed, identity, 200 + i);
                }
            }
        }
    }
    assert(timed.ready() && timed.discovery_.phase == DiscoveryPhase::DONE);
    for (uint8_t i = 0; i < 4; i++)
        assert(set_keys[i] == 1 && timed_slots[i].get_light_id() == i + 1);
    timed.clear_queue();
    timed_group_state.current_values.state = true;
    timed_group_state.remote_values = timed_group_state.current_values;
    timed_group.write_state(&timed_group_state);
    assert(timed.get_queue_size() == 1); // first real group control after timed discovery
    std::cout << "Simulated timed four-bulb onboarding: " << test_now - onboarding_started
              << " ms; four SET_KEY installs and four confirmed slots\n";

    // Exhaust the entire keyspace through the real loop and scan state machine.
    test_preferences.clear();
    TestController sweep;
    esp32_ble_tracker::ESP32BLETracker sweep_tracker;
    prepare(sweep, sweep_tracker);
    sweep.discovery_.phase = DiscoveryPhase::RECOVERY;
    sweep.set_repeat_count(5);
    test_advertisements.clear();
    const auto started = test_now;
    for (int step = 0; step < 1000000 && sweep.discovery_.phase != DiscoveryPhase::FAILED; step++) {
        test_now += 10;
        sweep.loop();
        sweep_tracker.tick(sweep);
        if (sweep.discovery_io_ == TestController::DiscoveryIO::STOPPING && !sweep_tracker.scanning)
            sweep.on_scan_end();
    }
    assert(sweep.discovery_.phase == DiscoveryPhase::FAILED && sweep.discovery_.candidate == 10000);
    assert(sweep_tracker.starts == 12500 && test_advertisements.size() == 12500);
    const auto sweep_finished = test_now;
    assert(sweep_finished - started == 4374950);
    unsigned probes = 0, wakes = 0;
    for (const auto &advertisement : test_advertisements) {
        std::vector<uint8_t> rf(15, 0);
        rf.insert(rf.end(), advertisement.begin() + 7, advertisement.end());
        WhiteningContext ctx;
        whitening_init(0x25, ctx);
        whitening_encode(rf, ctx);
        const auto type = ((rf[21] ^ DEFAULT_ENCRYPT_KEY[0]) >> 4) & 7;
        probes += type == 5;
        wakes += type == 0;
    }
    assert(probes == 10000 && wakes == 2500);

    // State-bearing heartbeats adopt the bound slot's state without transmitting.
    TestController telemetry;
    esp32_ble_tracker::ESP32BLETracker telemetry_tracker;
    FastconLight telemetry_slot(0);
    light::LightState telemetry_state;
    telemetry_state.output = &telemetry_slot;
    telemetry_slot.setup_state(&telemetry_state);
    telemetry_slot.set_controller(&telemetry);
    telemetry_slot.set_slot(1);
    telemetry_slot.bind_slot(2);
    telemetry.register_light(&telemetry_slot);
    telemetry.set_discovery(&telemetry_tracker, 4, 30);
    telemetry.tracker_ = &telemetry_tracker;
    telemetry.mesh_key_ = {0x31, 0x32, 0x33, 0x34};
    telemetry.discovery_.phase = DiscoveryPhase::DONE;
    receive(telemetry, state_heartbeat(telemetry.mesh_key_, 2, 0xff, true));
    assert(telemetry_state.current_values.is_on());
    assert(telemetry_state.current_values.get_brightness() == 1.0f);
    telemetry_slot.write_state(&telemetry_state); // ESPHome's follow-up write must be suppressed
    assert(telemetry.is_queue_empty());
    receive(telemetry, state_heartbeat(telemetry.mesh_key_, 2, 0xff)); // equal-state frame is a no-op
    assert(telemetry_state.current_values.is_on());
    assert(telemetry_state.current_values.get_brightness() == 1.0f);
    assert(telemetry.is_queue_empty());
    receive(telemetry, state_heartbeat(telemetry.mesh_key_, 2, 0xbf));
    assert(telemetry_state.current_values.get_brightness() < 1.0f);
    telemetry_slot.write_state(&telemetry_state);
    assert(telemetry.is_queue_empty());
    receive(telemetry, state_heartbeat(telemetry.mesh_key_, 2, 0x00));
    assert(!telemetry_state.current_values.is_on());
    telemetry_slot.write_state(&telemetry_state);
    assert(telemetry.is_queue_empty());
    receive(telemetry, state_heartbeat(telemetry.mesh_key_, 7, 0xff));
    assert(!telemetry_state.current_values.is_on());
    assert(telemetry.is_queue_empty());

    // A telemetry mirror must not survive an unready write_state early-return.
    TestController leak;
    esp32_ble_tracker::ESP32BLETracker leak_tracker;
    FastconLight leak_slot(0);
    light::LightState leak_state;
    leak_state.output = &leak_slot;
    leak_slot.setup_state(&leak_state);
    leak_slot.set_controller(&leak);
    leak_slot.set_slot(1);
    leak_slot.bind_slot(2);
    leak.register_light(&leak_slot);
    leak.set_discovery(&leak_tracker, 4, 30);
    leak.tracker_ = &leak_tracker;
    leak.mesh_key_ = {0x31, 0x32, 0x33, 0x34};
    leak.discovery_.phase = DiscoveryPhase::ENUMERATE;
    leak.discovery_.count = 1;
    leak.discovery_.bulbs[0].light_id = 2;
    leak.discovery_.bulbs[0].claimed = 1;
    leak.discovery_io_ = TestController::DiscoveryIO::SCAN;
    assert(!leak.ready());
    receive(leak, state_heartbeat(leak.mesh_key_, 2, 0xff));
    assert(leak_state.current_values.is_on());
    leak_slot.write_state(&leak_state); // discovery's unready early-return
    assert(leak.is_queue_empty());
    leak.discovery_.phase = DiscoveryPhase::DONE;
    assert(leak.ready());
    leak_slot.write_state(&leak_state); // matching user write must not be eaten by stale mirror
    assert(!leak.is_queue_empty());

    // A restored DONE controller periodically listens only when it has claimed bulbs.
    TestController steady;
    esp32_ble_tracker::ESP32BLETracker steady_tracker;
    prepare(steady, steady_tracker, 4);
    steady.discovery_.phase = DiscoveryPhase::DONE;
    steady.discovery_stopped_ = false;
    steady.discovery_.count = 1;
    steady.discovery_.bulbs[0].light_id = 2;
    steady.discovery_.bulbs[0].claimed = 1;
    steady.discovery_io_ = TestController::DiscoveryIO::SEND;
    steady.loop(); // enter REST and begin its timer
    assert(steady_tracker.starts == 0);
    test_now += 9999;
    steady.loop();
    assert(steady_tracker.starts == 0);
    test_now += 1;
    steady.loop();
    assert(steady_tracker.starts == 1 && steady.discovery_io_ == TestController::DiscoveryIO::SCAN);
    steady_tracker.tick(steady); // confirm asynchronous scan start
    test_now += 200;
    steady.loop();
    assert(steady.discovery_io_ == TestController::DiscoveryIO::STOPPING);
    steady_tracker.tick(steady); // scan-stop completion calls on_scan_end()
    steady.loop();
    assert(steady.discovery_io_ == TestController::DiscoveryIO::REST);
    test_now += 9999;
    steady.loop();
    assert(steady_tracker.starts == 1);
    test_now += 1;
    steady.loop();
    assert(steady_tracker.starts == 2 && steady.discovery_io_ == TestController::DiscoveryIO::SCAN);

    TestController no_claims;
    esp32_ble_tracker::ESP32BLETracker no_claims_tracker;
    prepare(no_claims, no_claims_tracker, 4);
    no_claims.discovery_.phase = DiscoveryPhase::DONE;
    no_claims.discovery_stopped_ = false;
    no_claims.discovery_io_ = TestController::DiscoveryIO::REST;
    no_claims.discovery_io_started_ = test_now;
    test_now += 20000;
    no_claims.loop();
    assert(no_claims_tracker.starts == 0);

    std::cout << "Simulated 10000-key sweep: " << sweep_finished - started << " ms; 10000 group probes plus 2500 reclaim WAKE rounds\n";
    std::cout << "Discovery runtime tests passed\n";
}
