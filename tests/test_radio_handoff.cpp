#include <cassert>
#include <iostream>
#include "fastcon_controller.h"
#include "fastcon_light.h"
#include "protocol.h"

using namespace esphome;
using namespace esphome::fastcon;

class TestController : public FastconController
{
public:
    using FastconController::generate_command;
    using FastconController::queue_;
    using FastconController::adv_state_;
    using FastconController::AdvertiseState;
    using FastconController::on_bridge_send_raw_;
    using FastconController::on_bridge_describe_;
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

    // A permanently rejected payload must not hold later lights behind it forever,
    // including when a provisional round-robin repeat was queued.
    for (int repeat : {1, 3})
    {
        TestController capped;
        capped.set_repeat_count(repeat);
        int rejected_sent = 0, later_sent = 0;
        capped.queueCommand(1, capped.single_control(1, {0xff}), [&] { ++rejected_sent; });
        capped.queueCommand(2, capped.single_control(2, {0xff}), [&] { ++later_sent; });
        test_advertise_result = 1;
        const auto before = test_advertisements.size();
        for (int attempt = 0; attempt < 3; ++attempt)
        {
            capped.loop();
            test_now += 250;
        }
        assert(test_advertisements.size() == before + 3);
        assert(capped.queue_.size() == 1 && capped.queue_.front().light_id == 2 &&
               "raw-config rejections must exhaust the shared cap and release the next light");
        assert(rejected_sent == 0);
        test_advertise_result = ESP_OK;
        assert(drain_controls(capped).size() == static_cast<size_t>(repeat));
        assert(later_sent == repeat && rejected_sent == 0);
    }
}

static void test_config_rejections_share_start_budget()
{
    for (bool mixed : {false, true})
    {
        for (bool start_first : {false, true})
        {
            TestController c;
            c.auto_raw_completion = false;
            c.set_repeat_count(2);
            int sent = 0;
            c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++sent; });
            c.queueCommand(2, c.single_control(2, {0xff}));
            esp_ble_gap_cb_param_t raw{}, started{};
            raw.adv_data_raw_cmpl.status = 1;
            const auto before = test_advertisements.size();
            for (int attempt = 0; attempt < 3; ++attempt)
            {
                // Mix synchronous raw-config, asynchronous raw+start, and synchronous
                // start rejections: each failed advertisement consumes exactly one try.
                test_advertise_result = mixed && attempt == 0 ? 1 : ESP_OK;
                test_start_advertise_result = mixed && attempt == 2 ? 1 : ESP_OK;
                c.loop();
                if (test_advertise_result == ESP_OK)
                {
                    started.adv_start_cmpl.status = mixed ? 1 : ESP_BT_STATUS_SUCCESS;
                    if (start_first && test_start_advertise_result == ESP_OK)
                        c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
                    raw.adv_data_raw_cmpl.status = mixed && attempt == 2 ? ESP_BT_STATUS_SUCCESS : 1;
                    c.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
                    if (!start_first && test_start_advertise_result == ESP_OK)
                        c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
                }
                if (attempt < 2)
                    assert(c.queue_.front().light_id == 1 && "one failed attempt consumes only one rejection");
                test_now += 50;
                c.loop(); // stop successful starts even if the payload was rejected
                test_now += 200;
                if (c.adv_state_ == TestController::AdvertiseState::GAP)
                    c.loop(); // finish the gap, without starting another attempt
            }
            test_advertise_result = ESP_OK;
            test_start_advertise_result = ESP_OK;
            assert(test_advertisements.size() == before + 3);
            assert(c.queue_.size() == 1 && c.queue_.front().light_id == 2 && sent == 0 &&
                   "raw and start failures must consume the same bounded attempt budget");
            c.auto_raw_completion = true;
            assert(drain_controls(c).size() == 2);
        }
    }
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
    controller.loop(); // First rejection is synchronous.
    test_now += 250;
    assert(controller.queue_.size() == 1);
    test_start_advertise_result = ESP_OK;
    controller.loop();
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    controller.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(controller.queue_.size() == 1 && sent == 0);
    test_start_advertise_result = 1;
    test_now += 250; // Asynchronous failures have the same backoff as rejected API calls.
    controller.loop();
    test_start_advertise_result = ESP_OK;
    assert(controller.queue_.empty() && sent == 0 && "async start failure must preserve synchronous rejection count");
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
    assert(c.adv_state_ == TestController::AdvertiseState::STOPPING);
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

static void test_single_light_transition_fairness()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    c.set_repeat_count(3);
    c.set_max_queue_size(3);
    std::vector<uint8_t> sent_ids;
    for (int tick = 0; tick < 100; ++tick)
    {
        // ESPHome's transitions write every light in the same order every loop.
        for (uint8_t id : {1, 2, 3})
            c.queueCommand(id, c.single_control(id, {static_cast<uint8_t>(0x80 | (tick % 127))}));
        const auto configs = test_advertisements.size();
        c.loop();
        if (configs != test_advertisements.size())
        {
            const auto &ad = test_advertisements.back();
            sent_ids.push_back(decode_control({ad.begin() + 7, ad.end()})[1]);
            esp_ble_gap_cb_param_t started{};
            c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        }
        test_now += 10;
    }
    assert(sent_ids.size() >= 6);
    for (size_t i = 0; i < 6; ++i)
        assert(sent_ids[i] == i % 3 + 1 && "in-place replacement must not starve fading lights");
}

static void test_stop_synchronous_rejection_cap()
{
    TestController c;
    test_stop_advertising_calls = 0;
    c.auto_stop_completion = false;
    c.queueCommand(1, c.single_control(1, {0xff}));
    c.loop();
    test_stop_advertising_result = 1;
    for (int tick = 0; tick < 700; ++tick) { test_now += 10; c.loop(); }
    test_stop_advertising_result = ESP_OK;
    assert(test_stop_advertising_calls == 24 && "synchronously rejected stops must have an attempt cap");
    assert(c.adv_state_ == TestController::AdvertiseState::IDLE);
    c.queueCommand(2, c.single_control(2, {0xff}));
    const auto starts = test_start_advertise_calls;
    c.loop();
    assert(test_start_advertise_calls == starts + 1 && "stop cap must release the queue");
}

static void test_async_start_persistent_rejection()
{
    TestController c;
    int sent = 0;
    c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++sent; });
    c.queueCommand(2, c.single_control(2, {0xff}), [&] { ++sent; });
    const auto starts = test_start_advertise_calls;
    for (int tick = 0; tick < 160; ++tick)
    {
        const auto before = test_start_advertise_calls;
        c.loop();
        if (before != test_start_advertise_calls)
        {
            esp_ble_gap_cb_param_t failed{};
            failed.adv_start_cmpl.status = 1;
            c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
        }
        test_now += 10;
    }
    assert(test_start_advertise_calls - starts == 6 && c.queue_.empty() && sent == 0 &&
           "async start rejection must be capped and paced too");
}

static void test_legacy_framing_unchanged()
{
    TestController c;
    c.queueCommand(1, c.single_control(1, {0xff}));
    c.loop();
    const auto &ad = test_advertisements.back();
    assert(ad.size() == 31 && ad[2] == 0x06 && ad[3] == 26 && test_adv_type == ADV_TYPE_NONCONN_IND);
}

static void test_group_color_baseline_requires_confirmation()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    TestLight bulb(1), group(0);
    bulb.set_controller(&c);
    group.set_controller(&c);
    c.register_light(&bulb);
    group.set_group_id(0);
    light::LightState bs, gs;
    bulb.setup_state(&bs);
    group.setup_state(&gs);
    bulb.write_state(&bs);
    group.write_state(&gs);
    c.clear_queue();
    const auto bulb_before = bulb.shown_;
    const auto group_before = group.shown_;
    gs.current_values.state = true;
    gs.current_values.red = 0;
    gs.remote_values = gs.current_values;
    group.write_state(&gs);
    assert(c.queue_.size() == 1 && decode_control(c.queue_.front().data)[0] == 0x93);
    assert(bulb.shown_ == bulb_before && group.shown_ == group_before);
    c.loop();
    assert(bulb.shown_ == bulb_before && group.shown_ == group_before);
    esp_ble_gap_cb_param_t failed{};
    failed.adv_start_cmpl.status = 1;
    c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &failed);
    assert(bulb.shown_ == bulb_before && group.shown_ == group_before);
    const auto frames = drain_controls(c);
    assert(frames.size() == 1 && bulb.shown_ != bulb_before && group.shown_ != group_before);
    assert(bulb.shown_ == group.shown_);
}

static void test_inflight_color_cannot_license_short_command()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    TestLight bulb(1);
    bulb.set_controller(&c);
    light::LightState state;
    bulb.setup_state(&state);
    state.current_values.red = 0;
    state.current_values.blue = 1;
    bulb.write_state(&state); // restored OFF blue
    c.clear_queue();
    state.current_values.red = 1;
    state.current_values.blue = 0;
    state.current_values.state = true;
    bulb.write_state(&state);
    c.loop(); // red awaits its start completion
    state.current_values.red = 0;
    state.current_values.blue = 1;
    bulb.write_state(&state);
    assert(decode_control(c.queue_.front().data)[0] == 0x72 && "pending red must not license a short blue ON");
    esp_ble_gap_cb_param_t started{};
    c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    const auto frames = drain_controls(c);
    assert(frames.size() == 1 && frames[0][2] == 0xff && frames[0][3] == 0xff && frames[0][4] == 0);
}

static void test_group_scene_queue_admission_is_atomic()
{
    TestController c;
    c.set_max_queue_size(2);
    c.queueCommand(3, c.single_control(3, {0xff}));
    assert(!c.send_group_scene(1, false, 50, {1, 2}, {1, 2}));
    assert(c.queue_.size() == 1 && c.queue_.front().light_id == 3);
    c.set_max_queue_size(3);
    assert(c.send_group_scene(1, false, 50, {1, 2}, {1, 2}));
    assert(c.queue_.size() == 3);
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    c.clear_queue();
    c.send_group_scene(1, false, 50, {1, 2}, {1, 2});
    const auto frames = drain_controls(c);
    assert(frames.size() == 2 && frames[0][0] == 0x43 && frames[1][0] == 0x4c);
}

static void test_rejected_group_does_not_mirror_members()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    TestLight bulb(1), group(0);
    bulb.set_controller(&c);
    group.set_controller(&c);
    c.register_light(&bulb);
    group.set_group_id(0);
    light::LightState bs, gs;
    bulb.setup_state(&bs);
    group.setup_state(&gs);
    bulb.write_state(&bs);
    group.write_state(&gs);
    c.clear_queue();
    const auto before = bulb.shown_;
    c.set_max_queue_size(1);
    c.queueCommand(2, c.single_control(2, {0xff}));
    gs.current_values.state = true;
    gs.current_values.red = 0;
    gs.remote_values = gs.current_values;
    group.write_state(&gs);
    assert(!bs.current_values.is_on() && bulb.shown_ == before);
    assert(c.queue_.size() == 1 && c.queue_.front().light_id == 2);
}

static void test_queued_color_cannot_license_short_command()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    TestLight bulb(1), group(0);
    bulb.set_controller(&c);
    group.set_controller(&c);
    c.register_light(&bulb);
    group.set_group_id(0);
    light::LightState bs, gs;
    bulb.setup_state(&bs);
    group.setup_state(&gs);
    bulb.write_state(&bs); // boot restore
    group.write_state(&gs); // boot restore (not sent)
    c.clear_queue();
    // Confirmed blue baseline.
    bs.current_values.state = true;
    bs.current_values.red = 0;
    bs.current_values.blue = 1;
    bulb.write_state(&bs);
    c.loop();
    esp_ble_gap_cb_param_t started{};
    c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    const auto baseline = bulb.shown_;
    assert(baseline.size() == 6 && "blue baseline must be confirmed");
    // An off touches the last write without moving the color baseline.
    bs.current_values.state = false;
    bulb.write_state(&bs);
    c.loop();
    c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
    assert(bulb.shown_ == baseline && "off must keep the color baseline");
    // A full red group write is queued; it reaches the bulb before any later member write.
    gs.current_values.state = true;
    gs.current_values.red = 1;
    gs.current_values.blue = 0;
    gs.remote_values = gs.current_values;
    group.write_state(&gs);
    assert(c.queue_.size() == 1 && decode_control(c.queue_.front().data)[0] == 0x93 && "red group write queued");
    // The bulb re-requests its baseline color while the red group write is still queued.
    bs.current_values.state = true;
    bs.current_values.red = 0;
    bs.current_values.blue = 1;
    bulb.write_state(&bs);
    assert(c.queue_.size() == 2 && "member write must be queued behind the group write");
    assert(decode_control(c.queue_[1].data)[0] == 0x72 &&
           "a queued full-color group write must not license a short member ON");
}

static void test_transition_writes_do_not_reset_start_budget()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    c.set_max_queue_size(3);
    test_start_advertise_result = 1;
    unsigned attempts[4] = {0, 0, 0, 0};
    unsigned attempts1_at_light2_first = 0;
    size_t seen = test_advertisements.size(); // earlier tests' advertisements are not control packets
    for (int tick = 0; tick < 800; ++tick)
    {
        // ESPHome's transitions write every light in the same order every loop.
        for (uint8_t id : {1, 2, 3})
            c.queueCommand(id, c.single_control(id, {0xff}));
        c.loop();
        for (size_t i = seen; i < test_advertisements.size(); i++)
        {
            const auto &ad = test_advertisements[i];
            const auto ctrl = decode_control(std::vector<uint8_t>(ad.begin() + 7, ad.end()));
            if (!ctrl.empty() && ctrl[1] >= 1 && ctrl[1] <= 3)
                attempts[ctrl[1]]++;
        }
        if (attempts[2] == 1)
            attempts1_at_light2_first = attempts[1];
        seen = test_advertisements.size();
        test_now += 10;
    }
    test_start_advertise_result = ESP_OK;
    assert(attempts[2] >= 1 && attempts[3] >= 1 &&
           "a persistently failing light must not starve the others during transitions");
    assert(attempts1_at_light2_first <= 3 &&
           "in-place replacement must not reset the start-rejection budget before the other lights are served");
}

static void test_lost_completion_does_not_wedge_queue()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    int sent = 0;
    c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++sent; });
    c.auto_raw_completion = false; // the raw-set completion is lost
    const auto starts = test_start_advertise_calls;
    for (int tick = 0; tick < 400; ++tick)
    {
        c.loop();
        test_now += 10;
    }
    assert(test_start_advertise_calls - starts == 3 && "lost completions must be capped like explicit rejections");
    assert(c.queue_.empty() && "the bounded retry must eventually release the queue");
    assert(sent == 0 && "an unconfirmed send must not update the baseline");
}

static void test_sync_start_failure_missing_raw_completion()
{
    const auto saved_now = test_now;
    for (uint32_t initial : {0U, UINT32_MAX - 15U})
    {
        test_now = initial; // unsigned deadline arithmetic must survive millis() wrap
        TestController c;
        c.auto_raw_completion = false;
        c.set_repeat_count(2);
        int failed_sent = 0, later_sent = 0;
        c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++failed_sent; });
        c.queueCommand(2, c.single_control(2, {0xff}), [&] { ++later_sent; });
        test_start_advertise_result = 1;
        const auto starts = test_start_advertise_calls;
        const auto stops = test_stop_advertising_calls;
        for (unsigned attempt = 0; attempt < 3; ++attempt)
        {
            c.loop();
            assert(test_start_advertise_calls == starts + attempt + 1);
            test_now += 999;
            c.loop();
            assert(test_start_advertise_calls == starts + attempt + 1 && failed_sent == 0);
            test_now += 1;
            c.loop(); // lost raw completion expires, retaining or dropping the attempt
            test_now += 249;
            c.loop();
            assert(test_start_advertise_calls == starts + attempt + 1 && "expired raw waits must back off");
            test_now += 1;
        }
        assert(c.queue_.size() == 1 && c.queue_.front().light_id == 2 &&
               "missing raw completion after rejected start must be bounded and capped");
        assert(test_stop_advertising_calls == stops && "synchronous start failures never enter the stop handler");
        c.auto_raw_completion = true;
        test_start_advertise_result = ESP_OK;
        assert(drain_controls(c).size() == 2 && later_sent == 2 && failed_sent == 0);
    }

    // A delayed raw completion arriving before the deadline finishes the rejected
    // attempt normally, without charging a second rejection or invoking on_sent.
    TestController c;
    c.auto_raw_completion = false;
    int sent = 0;
    c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++sent; });
    test_start_advertise_result = 1;
    c.loop();
    test_now += 999;
    c.loop();
    esp_ble_gap_cb_param_t raw{};
    c.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
    assert(c.queue_.size() == 1 && c.queue_.front().start_rejections == 1 && sent == 0);
    test_start_advertise_result = ESP_OK;
    c.auto_raw_completion = true;
    assert(drain_controls(c).size() == 1 && sent == 1);
    test_now = saved_now;
}

static void test_color_in_flight_is_scoped_to_targets()
{
    // Own writes, member singles, overlapping numbered groups and All can change
    // this target's baseline; unrelated singles/groups must not add color bytes.
    for (bool group_target : {false, true})
        for (bool active : {false, true})
            for (int pending = 0; pending < 5; ++pending)
            {
                TestController c;
                c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
                TestLight bulb(1), group(0);
                bulb.set_controller(&c);
                group.set_controller(&c);
                group.set_group_id(1);
                light::LightState bs, gs;
                bs.output = &bulb;
                bulb.setup_state(&bs);
                group.setup_state(&gs);
                group.add_member(&bs);
                bulb.write_state(&bs);
                group.write_state(&gs);
                c.clear_queue();
                const std::vector<uint8_t> full{0xff, 0, 0xff, 0, 0, 0};
                if (pending < 2)
                    c.queueCommand(pending + 1, c.single_control(pending + 1, full), [] {});
                else if (pending == 2)
                    c.send_group(2, full, {1}, [] {});
                else if (pending == 3)
                    c.send_group(3, full, {2}, [] {});
                else
                    c.send_group(0, full, {}, [] {}); // All covers even undeclared members
                if (active)
                    c.loop(); // no start confirmation yet
                auto &state = group_target ? gs : bs;
                auto &target = group_target ? group : bulb;
                state.current_values.state = true;
                state.remote_values = state.current_values;
                target.write_state(&state);
                const auto frame = decode_control(c.queue_.back().data);
                const bool overlaps = pending == 0 || pending == 2 || pending == 4;
                const uint8_t expected = group_target ? (overlaps ? 0x93 : 0x43) : (overlaps ? 0x72 : 0x22);
                assert(frame[0] == expected &&
                       "only full-color commands affecting this bulb or its groups may force a full ON");
            }
}

static void test_short_group_on_remembers_confirmed_member_brightness()
{
    for (bool raw_failure : {false, true})
    {
        TestController c;
        c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        TestLight bulb(1), unknown(2), group(0);
        for (auto *item : {&bulb, &unknown, &group}) item->set_controller(&c);
        c.register_light(&bulb);
        c.register_light(&unknown);
        group.set_group_id(0);
        light::LightState bs, us, gs;
        bulb.setup_state(&bs);
        unknown.setup_state(&us);
        group.setup_state(&gs);
        bs.current_values.brightness = 0.25f;
        bs.current_values.red = 1;
        bs.current_values.blue = 0;
        gs.current_values.brightness = 0.75f;
        gs.current_values.red = 0;
        gs.current_values.blue = 1;
        bs.remote_values = bs.current_values;
        gs.remote_values = gs.current_values;
        bulb.write_state(&bs);
        unknown.write_state(&us);
        unknown.shown_.clear(); // short ON must not invent an unknown color baseline
        group.write_state(&gs);
        c.clear_queue();
        const auto before = bulb.shown_;
        gs.current_values.state = true;
        gs.remote_values = gs.current_values;
        const auto brightness = c.get_light_data(gs.current_values)[0] & 0x7f;
        group.write_state(&gs);
        assert(decode_control(c.queue_.front().data)[0] == 0x43 && "group ON is short");
        assert(bulb.shown_ == before && unknown.shown_.empty());
        assert(!c.color_in_flight(1) && "a short group ON callback does not represent pending color");
        assert(bs.current_values.brightness == 0.75f && bs.current_values.red == 1 && bs.current_values.blue == 0);
        bulb.write_state(&bs); // ESPHome's mirrored write must not send again
        assert(c.queue_.size() == 1);
        c.auto_raw_completion = !raw_failure;
        c.loop();
        assert(bulb.shown_ == before);
        esp_ble_gap_cb_param_t raw{}, started{};
        raw.adv_data_raw_cmpl.status = raw_failure ? 1 : ESP_BT_STATUS_SUCCESS;
        started.adv_start_cmpl.status = raw_failure ? ESP_BT_STATUS_SUCCESS : 1;
        if (raw_failure) c.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &raw);
        c.gap_event_handler(ESP_GAP_BLE_ADV_START_COMPLETE_EVT, &started);
        assert(bulb.shown_ == before && "rejected short group ON must not change remembered brightness");
        c.auto_raw_completion = true;
        assert(drain_controls(c).size() == 1);
        auto expected = before;
        expected[0] = brightness;
        assert(bulb.shown_ == expected && "confirmed short group ON remembers brightness but keeps the member color");
        assert(unknown.shown_.empty());
        bs.current_values.state = false;
        bulb.write_state(&bs);
        bs.current_values.state = true;
        bulb.write_state(&bs);
        assert(decode_control(c.queue_.back().data)[0] == 0x22 && "later member ON needs no redundant full color");
        c.clear_queue();
        gs.current_values.state = false;
        gs.remote_values = gs.current_values;
        group.write_state(&gs);
        drain_controls(c);
        assert(bulb.shown_ == expected && "short group OFF preserves remembered brightness and color");
    }
}

static void test_lost_completion_with_unconfirmed_stop_does_not_wedge_queue()
{
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    int lost_sent = 0;
    c.queueCommand(1, c.single_control(1, {0xff}), [&] { ++lost_sent; });
    c.queueCommand(2, c.single_control(2, {0xff}));
    c.auto_raw_completion = false;  // the raw-set completion is lost
    c.auto_stop_completion = false; // and the stop is never confirmed either
    const auto starts = test_start_advertise_calls;
    for (int tick = 0; tick < 6000; ++tick)
    {
        c.loop();
        test_now += 10;
    }
    assert(c.queue_.empty() && "giving up on the stop must also give up on the pending command");
    // Light 1 uses up its three attempts, and light 2 does the same behind it
    assert(test_start_advertise_calls - starts == 6 && "each unconfirmed command is capped like a rejected one");
    assert(lost_sent == 0 && "an unconfirmed send must not update the baseline");
}

static void test_bridge_payloads_replace_in_place()
{
    TestController c;
    c.set_max_queue_size(2);
    assert(c.send_raw(7, {0x01}));
    assert(c.send_raw(8, {0x02}));
    // A newer payload under the same key takes the older one's place in the queue
    assert(c.send_raw(7, {0x03}));
    assert(c.queue_.size() == 2);
    assert(c.queue_.front().data == std::vector<uint8_t>{0x03} && "a bridge key must keep its queue position");
    assert(c.queue_.back().data == std::vector<uint8_t>{0x02});
    assert(!c.send_raw(9, {0x04}) && "a full queue must be reported to the caller");
    assert(!c.send_raw(7, {}) && "an empty payload is refused");
    assert(c.send_raw(7, std::vector<uint8_t>(24, 0x05)) && "24 bytes fill an advertisement");
    assert(!c.send_raw(7, std::vector<uint8_t>(25, 0x05)) && "25 bytes do not fit in an advertisement");
    assert(!c.send_raw(0x80000000, {0x06}) && "a key that would wrap past the bridge's range is refused");
    assert(c.queue_.size() == 2 && c.queue_.front().data.size() == 24 && "a refused payload leaves the queue alone");

    // Bridge key 7 and YAML light 7 are different slots
    TestController shared;
    shared.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    const auto light_7 = shared.single_control(7, {0xff});
    assert(shared.queueCommand(7, light_7));
    assert(shared.send_raw(7, {0x07}));
    assert(shared.queue_.size() == 2 && "a bridge payload must not replace a light's command");
    assert(shared.queue_.front().data == light_7);
    assert(shared.queue_.back().data == std::vector<uint8_t>{0x07});
}

// The esphome.fastcon_sent events fired since the last call, as "key/seq/result"
static std::vector<std::string> take_sent_reports()
{
    std::vector<std::string> reports;
    for (const auto &event : api::test_events)
    {
        if (event.first != "esphome.fastcon_sent")
            continue;
        assert(event.second.size() == 5 && event.second.at("device") == "test-bridge");
        assert(event.second.at("protocol") == "1");
        reports.push_back(event.second.at("key") + "/" + event.second.at("seq") + "/" + event.second.at("result"));
    }
    api::test_events.clear();
    return reports;
}

static void run_loops(TestController &c, int loops)
{
    for (int i = 0; i < loops; i++)
    {
        c.loop();
        test_now += 10;
    }
}

static void test_bridge_reports_each_payload_once()
{
    using Reports = std::vector<std::string>;
    api::test_events.clear();
    {
        // Sent: one report, with the caller's seq, however often it is repeated
        TestController c;
        c.set_repeat_count(3);
        c.on_bridge_send_raw_(7, "0102", 41);
        assert(c.queue_.front().data == (std::vector<uint8_t>{0x01, 0x02}));
        run_loops(c, 100);
        assert(c.queue_.empty());
        assert(take_sent_reports() == Reports{"7/41/sent"});
    }
    {
        // A payload replaced while it waits is not reported; the newer one is, under its own seq
        TestController c;
        c.on_bridge_send_raw_(7, "01", 1);
        c.on_bridge_send_raw_(7, "02", 2);
        run_loops(c, 100);
        assert(take_sent_reports() == Reports{"7/2/sent"});
    }
    {
        // Refused on arrival: each is reported as dropped at once
        TestController c;
        c.on_bridge_send_raw_(-1, "01", 3);
        c.on_bridge_send_raw_(7, "012", 4);
        c.on_bridge_send_raw_(7, "zz", 5);
        c.on_bridge_send_raw_(7, std::string(50, '0'), 6);
        c.on_bridge_send_raw_(7, "", 7);
        assert(c.queue_.empty());
        run_loops(c, 3);
        assert((take_sent_reports() == Reports{"-1/3/dropped", "7/4/dropped", "7/5/dropped", "7/6/dropped", "7/7/dropped"}));
    }
    {
        // No room in the queue
        TestController c;
        c.set_max_queue_size(1);
        c.on_bridge_send_raw_(1, "01", 8);
        c.on_bridge_send_raw_(2, "02", 9);
        run_loops(c, 100);
        assert((take_sent_reports() == Reports{"2/9/dropped", "1/8/sent"}));
    }
    {
        // Given up on after repeated rejections: dropped, not silence
        TestController c;
        c.on_bridge_send_raw_(7, "01", 10);
        test_start_advertise_result = 1;
        run_loops(c, 200);
        test_start_advertise_result = ESP_OK;
        assert(c.queue_.empty());
        assert(take_sent_reports() == Reports{"7/10/dropped"});
    }
    {
        // The same when the retry finds the queue full of newer payloads
        TestController c;
        c.set_max_queue_size(1);
        c.on_bridge_send_raw_(1, "01", 11);
        c.auto_raw_completion = false;
        c.loop(); // payload 1 is on the air, its completion still to come
        assert(c.queue_.empty());
        c.on_bridge_send_raw_(2, "02", 12);
        esp_ble_gap_cb_param_t rejected{};
        rejected.adv_data_raw_cmpl.status = 1;
        c.gap_event_handler(ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT, &rejected);
        c.auto_raw_completion = true;
        run_loops(c, 100);
        assert((take_sent_reports() == Reports{"1/11/dropped", "2/12/sent"}));
    }
    {
        // clear_queue() drops what waits, and says so
        TestController c;
        c.on_bridge_send_raw_(7, "01", 13);
        c.clear_queue();
        run_loops(c, 3);
        assert(take_sent_reports() == Reports{"7/13/dropped"});
    }
    {
        // With no API client nothing is fired, and nothing is kept for whoever connects next
        TestController c;
        api::test_api_connected = false;
        c.on_bridge_send_raw_(7, "01", 14);
        run_loops(c, 100);
        api::test_api_connected = true;
        run_loops(c, 3);
        assert(c.queue_.empty() && "the payload itself still goes out");
        assert(api::test_events.empty());
    }
    {
        // A YAML light's command that is dropped is not a bridge payload
        TestController c;
        c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
        c.queueCommand(7, c.single_control(7, {0xff}));
        test_start_advertise_result = 1;
        run_loops(c, 200);
        test_start_advertise_result = ESP_OK;
        assert(c.queue_.empty() && api::test_events.empty());
    }
}

static void test_bridge_describe_requests_queue_up()
{
    api::test_events.clear();
    TestController c;
    c.set_mesh_key({0x31, 0x32, 0x33, 0x34});
    FastconLight bulb(4);
    bulb.set_describe_name("Bulb");
    c.register_light(&bulb);

    c.on_bridge_describe_(1);
    c.on_bridge_describe_(2);
    run_loops(c, 10);
    std::vector<std::string> seen;
    for (const auto &event : api::test_events)
    {
        assert(event.first == "esphome.fastcon_config");
        seen.push_back(event.second.at("request") + ":" + event.second.at("type"));
    }
    assert((seen == std::vector<std::string>{"1:light", "1:done", "2:light", "2:done"}) &&
           "a second request must not take away the first one's answer");
    assert(api::test_events[0].second.at("light_id") == "4" && api::test_events[0].second.at("name") == "Bulb");
    assert(api::test_events[1].second.at("lights") == "1" && api::test_events[1].second.at("mesh_key") == "31323334");
    api::test_events.clear();

    // Only so many may wait at once; later ones can ask again
    for (int request = 10; request < 20; request++)
        c.on_bridge_describe_(request);
    run_loops(c, 30);
    assert(api::test_events.size() == 8 && api::test_events.back().second.at("request") == "13");
    api::test_events.clear();
    c.on_bridge_describe_(20);
    run_loops(c, 5);
    assert(api::test_events.size() == 2 && api::test_events.back().second.at("request") == "20");
    api::test_events.clear();
}

int main(int argc, char **argv)
{
    unsigned ran = 0;
    if (argc == 1 || std::string(argv[1]) == "test_bridge_reports_each_payload_once") { test_bridge_reports_each_payload_once(); ++ran; std::cout << "PASS test_bridge_reports_each_payload_once\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_bridge_describe_requests_queue_up") { test_bridge_describe_requests_queue_up(); ++ran; std::cout << "PASS test_bridge_describe_requests_queue_up\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_short_group_on_remembers_confirmed_member_brightness") { test_short_group_on_remembers_confirmed_member_brightness(); ++ran; std::cout << "PASS test_short_group_on_remembers_confirmed_member_brightness\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_color_in_flight_is_scoped_to_targets") { test_color_in_flight_is_scoped_to_targets(); ++ran; std::cout << "PASS test_color_in_flight_is_scoped_to_targets\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_sync_start_failure_missing_raw_completion") { test_sync_start_failure_missing_raw_completion(); ++ran; std::cout << "PASS test_sync_start_failure_missing_raw_completion\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_config_rejections_share_start_budget") { test_config_rejections_share_start_budget(); ++ran; std::cout << "PASS test_config_rejections_share_start_budget\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_lost_completion_with_unconfirmed_stop_does_not_wedge_queue") { test_lost_completion_with_unconfirmed_stop_does_not_wedge_queue(); ++ran; std::cout << "PASS test_lost_completion_with_unconfirmed_stop_does_not_wedge_queue\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_bridge_payloads_replace_in_place") { test_bridge_payloads_replace_in_place(); ++ran; std::cout << "PASS test_bridge_payloads_replace_in_place\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_replaced_color_write") { test_replaced_color_write(); ++ran; std::cout << "PASS test_replaced_color_write\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_group_replacement_order") { test_group_replacement_order(); ++ran; std::cout << "PASS test_group_replacement_order\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_numbered_group_replacement_order") { test_numbered_group_replacement_order(); ++ran; std::cout << "PASS test_numbered_group_replacement_order\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_replaced_repeats_and_single_light") { test_replaced_repeats_and_single_light(); ++ran; std::cout << "PASS test_replaced_repeats_and_single_light\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_config_immediate_failure_retry") { test_config_immediate_failure_retry(); ++ran; std::cout << "PASS test_config_immediate_failure_retry\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_config_async_failure_no_sent") { test_config_async_failure_no_sent(); ++ran; std::cout << "PASS test_config_async_failure_no_sent\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_start_persistent_rejection") { test_start_persistent_rejection(); ++ran; std::cout << "PASS test_start_persistent_rejection\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_start_single_rejection_paced_recovery") { test_start_single_rejection_paced_recovery(); ++ran; std::cout << "PASS test_start_single_rejection_paced_recovery\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_group_scene_preeffect_drop_drops_scene") { test_group_scene_preeffect_drop_drops_scene(); ++ran; std::cout << "PASS test_group_scene_preeffect_drop_drops_scene\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_start_mixed_failures_accumulate") { test_start_mixed_failures_accumulate(); ++ran; std::cout << "PASS test_start_mixed_failures_accumulate\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_start_failure_retry") { test_start_failure_retry(); ++ran; std::cout << "PASS test_start_failure_retry\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_async_start_failure_retry") { test_async_start_failure_retry(); ++ran; std::cout << "PASS test_async_start_failure_retry\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_failed_inflight_newer_wins") { test_failed_inflight_newer_wins(); ++ran; std::cout << "PASS test_failed_inflight_newer_wins\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_async_repeat_and_group_supersession") { test_async_repeat_and_group_supersession(); ++ran; std::cout << "PASS test_async_repeat_and_group_supersession\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_failed_command_capacity") { test_failed_command_capacity(); ++ran; std::cout << "PASS test_failed_command_capacity\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_failed_group_newer_member_single") { test_failed_group_newer_member_single(); ++ran; std::cout << "PASS test_failed_group_newer_member_single\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_stop_failed_completion") { test_stop_failed_completion(); ++ran; std::cout << "PASS test_stop_failed_completion\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_stop_missing_completion") { test_stop_missing_completion(); ++ran; std::cout << "PASS test_stop_missing_completion\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_stop_immediate_failure") { test_stop_immediate_failure(); ++ran; std::cout << "PASS test_stop_immediate_failure\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_stop_attempt_cap") { test_stop_attempt_cap(); ++ran; std::cout << "PASS test_stop_attempt_cap\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_single_light_transition_fairness") { test_single_light_transition_fairness(); ++ran; std::cout << "PASS test_single_light_transition_fairness\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_stop_synchronous_rejection_cap") { test_stop_synchronous_rejection_cap(); ++ran; std::cout << "PASS test_stop_synchronous_rejection_cap\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_async_start_persistent_rejection") { test_async_start_persistent_rejection(); ++ran; std::cout << "PASS test_async_start_persistent_rejection\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_legacy_framing_unchanged") { test_legacy_framing_unchanged(); ++ran; std::cout << "PASS test_legacy_framing_unchanged\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_group_color_baseline_requires_confirmation") { test_group_color_baseline_requires_confirmation(); ++ran; std::cout << "PASS test_group_color_baseline_requires_confirmation\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_inflight_color_cannot_license_short_command") { test_inflight_color_cannot_license_short_command(); ++ran; std::cout << "PASS test_inflight_color_cannot_license_short_command\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_group_scene_queue_admission_is_atomic") { test_group_scene_queue_admission_is_atomic(); ++ran; std::cout << "PASS test_group_scene_queue_admission_is_atomic\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_rejected_group_does_not_mirror_members") { test_rejected_group_does_not_mirror_members(); ++ran; std::cout << "PASS test_rejected_group_does_not_mirror_members\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_queued_color_cannot_license_short_command") { test_queued_color_cannot_license_short_command(); ++ran; std::cout << "PASS test_queued_color_cannot_license_short_command\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_transition_writes_do_not_reset_start_budget") { test_transition_writes_do_not_reset_start_budget(); ++ran; std::cout << "PASS test_transition_writes_do_not_reset_start_budget\n"; }
    if (argc == 1 || std::string(argv[1]) == "test_lost_completion_does_not_wedge_queue") { test_lost_completion_does_not_wedge_queue(); ++ran; std::cout << "PASS test_lost_completion_does_not_wedge_queue\n"; }
    assert(ran > 0 && "unknown test selector");
}
