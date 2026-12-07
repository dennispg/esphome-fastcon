#pragma once

#include <algorithm>
#include <array>
#include <deque>
#include <functional>
#include <initializer_list>
#include <mutex>
#include <string>
#include <vector>
#include "esphome/core/defines.h"
#include "esphome/core/automation.h"
#include "esphome/core/component.h"
#include "esphome/core/helpers.h"
#include "esphome/components/esp32_ble_server/ble_server.h"
#include <esp_bt.h>
#include <esp_gap_ble_api.h>
#include "esphome/components/light/light_state.h"
#ifdef USE_FASTCON_BRIDGE
#include <map>
#include "esphome/components/api/custom_api_device.h"
#endif
#ifdef USE_FASTCON_BRIDGE_RX
#include <array>
#include "esphome/components/esp32_ble_tracker/esp32_ble_tracker.h"
#endif

namespace esphome
{
    namespace fastcon
    {
        class FastconLight;

        class FastconController : public Component
#ifdef USE_FASTCON_BRIDGE
            ,
                                  public api::CustomAPIDevice
#endif
#ifdef USE_FASTCON_BRIDGE_RX
            ,
                                  public esp32_ble_tracker::ESPBTDeviceListener
#endif
        {
        public:
            FastconController() = default;

            void setup() override;
            void loop() override;

            // ---- Radio bridge ----
            // Queue a ready-made payload: the manufacturer data that follows the company id, already
            // encrypted and whitened by the caller. Nothing here looks at or changes it, so the
            // mesh key and the protocol can live outside the firmware. A newer payload with the
            // same key replaces one still waiting, like commands for one light. Returns false,
            // with a warning, if the payload doesn't fit in an advertisement or the queue is full.
            // seq is the caller's own number for this payload; the esphome.fastcon_sent event
            // that reports what became of it carries it back.
            bool send_raw(uint32_t key, const std::vector<uint8_t> &payload, int32_t seq = 0);

#ifdef USE_FASTCON_BRIDGE_RX
            // Open a listen window (1 to 300 seconds). While it is open, each FastCon advertisement
            // heard is reported to Home Assistant as an esphome.fastcon_advertisement event with
            // this device's name, the sender's address, the signal strength and the payload as
            // hex. Calling it again restarts the window.
            void listen(uint32_t seconds);
            bool is_listening() const { return listening_; }
            // Whether the window starts and stops scans itself. Off when the tracker scans
            // continuously anyway, so its scanning is left alone.
            void set_listen_manages_scan(bool manages) { listen_manages_scan_ = manages; }
            // Called by esp32_ble_tracker for every advertisement it hears
            bool parse_device(const esp32_ble_tracker::ESPBTDevice &device) override;
#endif

            // 1 byte (off, or on + brightness) or 6 bytes (on + brightness, then blue, red, green, warm, cold)
            std::vector<uint8_t> get_light_data(const light::LightColorValues &values);
            std::vector<uint8_t> single_control(uint32_t addr, const std::vector<uint8_t> &light_data);

            bool queueCommand(uint32_t light_id_, const std::vector<uint8_t> &data,
                              std::function<void()> on_sent = {},
                              const std::vector<uint8_t> &member_light_ids = {}, bool changes_color = true,
                              int32_t raw_seq = 0);

            // Only pending full-color commands whose targets overlap this bulb/group
            // invalidate its baseline. Group 0 always overlaps every light.
            bool color_in_flight(uint8_t id, bool is_group = false,
                                 const std::vector<uint8_t> &member_light_ids = {}) const;
            void clear_queue();
            bool is_queue_empty() const
            {
                std::lock_guard<std::mutex> lock(queue_mutex_);
                return queue_.empty();
            }
            size_t get_queue_size() const
            {
                std::lock_guard<std::mutex> lock(queue_mutex_);
                return queue_.size();
            }
            void set_max_queue_size(size_t size) { max_queue_size_ = size; }
            // How many times each command is broadcast (interleaved across lights)
            void set_repeat_count(uint8_t count) { repeat_count_ = count < 1 ? 1 : count; }

            void set_mesh_key(std::array<uint8_t, 4> key)
            {
                mesh_key_ = key;
                has_mesh_key_ = true;
            }
            void set_adv_interval_min(uint16_t val) { adv_interval_min_ = val; }
            void set_adv_interval_max(uint16_t val)
            {
                adv_interval_max_ = val;
                if (adv_interval_max_ < adv_interval_min_)
                {
                    adv_interval_max_ = adv_interval_min_;
                }
            }
            void set_adv_duration(uint16_t val) { adv_duration_ = val; }
            void set_adv_gap(uint16_t val) { adv_gap_ = val; }
            // Advertising TX power. Left at the Bluetooth stack's default unless set.
            void set_tx_power(esp_power_level_t level)
            {
                tx_power_ = level;
                has_tx_power_ = true;
            }

            // Registered with esp32_ble: reports when the Bluetooth controller rejects our advertising
            // data or start/stop asynchronously (the API calls themselves can still return ESP_OK).
            void gap_event_handler(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param);

            // ---- Group control ----
            // One broadcast that every bulb in the group obeys (group 0 is the app's "All" group).
            // light_data is the same 1- or 6-byte light data as for single control. Commands still
            // queued for member_light_ids are dropped, since the group command supersedes them.
            bool send_group(uint8_t group_id, const std::vector<uint8_t> &light_data,
                            const std::vector<uint8_t> &member_light_ids, std::function<void()> on_sent = {});
            // Start one of the bulbs' built-in effects on a group; the bulbs then run it by themselves.
            // flash jumps between the steps, otherwise they fade. speed is 1-100, higher is faster.
            // steps: up to 9, each a bit set of 0x01 blue, 0x02 red, 0x04 green, 0x08 warm white,
            // 0x10 cold white (0x00 is off). An "on" for the group goes out first, so it also starts from off.
            // Like send_group, commands still queued for member_light_ids are dropped.
            bool send_group_scene(uint8_t group_id, bool flash, uint8_t speed, std::vector<uint8_t> steps,
                                  const std::vector<uint8_t> &member_light_ids = {});
            // Store a group number in one bulb (kept by the bulb; 0 removes it from its group)
            void send_set_group(uint8_t light_id, uint8_t group_id);
            // Every single-bulb light, so group 0 ("All") can mirror its state onto all of them
            void register_light(FastconLight *light) { lights_.push_back(light); }
            const std::vector<FastconLight *> &get_lights() const { return lights_; }
            // Every group light, so fastcon.assign_members can find a group by its light entity
            void register_group(FastconLight *group) { groups_.push_back(group); }
            // Write a group light's number into each of its member bulbs (a one-off setup step)
            void assign_members(light::LightState *group);
            // The same for every group light that has members (group 0 needs no assigning)
            void assign_all_members();

        protected:
            // One pending command per light, replaced in place for fair transitions.
            // Group keys instead move to the tail to preserve overlapping group order.
            struct Command
            {
                uint32_t light_id;
                std::vector<uint8_t> data;
                uint8_t sends_left;
                std::function<void()> on_sent{};
                uint64_t generation{0};
                uint8_t start_rejections{0};
                std::vector<uint8_t> member_light_ids{};
                // Short group ON callbacks remember brightness, not a new color.
                bool changes_color{true};
                // A radio bridge payload's number from its caller, for the report if it is dropped
                int32_t raw_seq{0};
            };
            static constexpr uint8_t MAX_START_REJECTIONS = 3;

            void retain_failed_command_(const Command &cmd); // queue_mutex_ held
            void finish_active_command_();
            // Tell the radio bridge's caller that a queued command is being dropped, if it is
            // one of its payloads (see report_sent_)
            void report_dropped_(const Command &cmd);
            bool active_raw_done_{false};
            bool active_raw_ok_{false};
            bool active_start_done_{false};
            bool active_start_ok_{false};
            bool config_retry_pending_{false};
            uint32_t config_retry_at_{0};
            static constexpr uint32_t CONFIG_RETRY_MS = 250;
            static constexpr uint32_t RAW_COMPLETION_TIMEOUT_MS = 1000;
            uint64_t next_generation_{0};
            Command active_command_{};
            bool active_command_pending_{false};
            bool active_command_superseded_{false};
            std::function<void()> active_on_sent_;

            std::deque<Command> queue_;
            mutable std::mutex queue_mutex_;
            size_t max_queue_size_{100};
            uint8_t repeat_count_{1};
            std::vector<FastconLight *> lights_;
            std::vector<FastconLight *> groups_;
            // Queue keys outside the 1-255 light ids, so each group and each bulb's set-group
            // command gets its own "newest wins" slot
            static constexpr uint32_t GROUP_QUEUE_KEY = 0x10000;     // + group id (steady state or effect)
            static constexpr uint32_t SET_GROUP_QUEUE_KEY = 0x20000; // + light id
            static constexpr uint32_t GROUP_ON_QUEUE_KEY = 0x30000;  // + group id (the "on" sent before an effect)
            static constexpr uint32_t RAW_QUEUE_KEY = 0x80000000;    // + the caller's key (radio bridge)
            // What fits after the flags (3 bytes) and the manufacturer data header (4) in a 31-byte advertisement
            static constexpr size_t MAX_PAYLOAD_SIZE = 24;

#ifdef USE_FASTCON_BRIDGE
            // The fastcon_send_raw action Home Assistant calls: data is the payload as hex,
            // seq the caller's number for it
            void on_bridge_send_raw_(int32_t key, std::string data, int32_t seq);
            // The fastcon_describe action Home Assistant calls: reports the lights, groups and
            // effects declared in the config as esphome.fastcon_config events, each carrying
            // the caller's request number, and a last one of type "done". A request that
            // arrives while another is still being answered is answered after it.
            void on_bridge_describe_(int32_t request);
            // The events still to go out, one per loop so they don't crowd the API connection
            std::deque<std::map<std::string, std::string>> describe_queue_;
            // How many requests' answers may wait at once
            static constexpr uint8_t MAX_DESCRIBE_REQUESTS = 4;
            uint8_t describe_requests_{0};
            // The version of what the bridge's actions take and its events hold, sent with
            // the events as "protocol". Raise it when a change needs Home Assistant's side
            // to change too; the integration says which version it needs at least.
            static constexpr uint8_t BRIDGE_PROTOCOL = 1;

            // Queue an esphome.fastcon_sent event for a fastcon_send_raw payload: sent once it
            // has gone out, or dropped if it never will (refused on arrival, no room in the
            // queue, or given up on after repeated failures). Each carries this device's
            // name and the caller's key and seq. A payload replaced by a newer one with the
            // same key is not reported; the newer one is.
            struct SentReport
            {
                int64_t key;
                int32_t seq;
                bool sent;
            };
            void report_sent_(int64_t key, int32_t seq, bool sent);
            static constexpr size_t MAX_SENT_REPORTS = 32;
            std::deque<SentReport> sent_queue_;
#endif
#ifdef USE_FASTCON_BRIDGE_RX
            // The fastcon_listen action Home Assistant calls
            void on_bridge_listen_(int32_t seconds);
            // Starts, keeps alive and ends the listen window's scan
            void listen_loop_(uint32_t now);

            static constexpr uint32_t MAX_LISTEN_SECONDS = 300;
            // An identical advertisement from the same sender is reported once per this long,
            // since bulbs repeat each one many times
            static constexpr uint32_t REPORT_REPEAT_MS = 1000;
            struct Reported
            {
                uint32_t hash;
                uint32_t at;
            };
            std::array<Reported, 16> reported_{};
            uint8_t reported_next_{0};

            bool listening_{false};
            bool listen_manages_scan_{true};
            bool listen_started_scan_{false};
            // The window closed while its scan could not be stopped yet
            bool listen_stop_owed_{false};
            uint32_t listen_start_{0};
            uint32_t listen_duration_{0};
#endif

            // Drop anything still queued (including pending repeats) for these bulbs or queue keys
            void drop_queued_(const std::vector<uint8_t> &light_ids, std::initializer_list<uint32_t> keys);

            enum class AdvertiseState
            {
                IDLE,
                ADVERTISING,
                STOPPING,
                GAP
            };

            AdvertiseState adv_state_{AdvertiseState::IDLE};
            uint32_t state_start_time_{0};
            // Pace rejected requests and watchdog retries; permit late completions before giving up.
            static constexpr uint32_t STOP_RETRY_MS = 250;
            static constexpr uint8_t STOP_MAX_ATTEMPTS = 24;
            uint32_t stop_attempt_at_{0};
            uint8_t stop_attempts_{0};

            // Protocol implementation
            std::vector<uint8_t> generate_command(uint8_t n, uint32_t light_id_, const std::vector<uint8_t> &data, bool forward = true);

            std::array<uint8_t, 4> mesh_key_{};
            // A controller that is only a radio bridge has none
            bool has_mesh_key_{false};

            uint16_t adv_interval_min_{0x20};
            uint16_t adv_interval_max_{0x40};
            uint16_t adv_duration_{50};
            uint16_t adv_gap_{10};
            esp_power_level_t tx_power_{ESP_PWR_LVL_P9};
            bool has_tx_power_{false};
            bool tx_power_applied_{false};

            static const uint16_t MANUFACTURER_DATA_ID = 0xfff0;
        };

        // fastcon.set_group: write a group number into one bulb (a one-off setup step)
        template <typename... Ts>
        class SetGroupAction : public Action<Ts...>, public Parented<FastconController>
        {
        public:
            TEMPLATABLE_VALUE(uint8_t, light_id)
            TEMPLATABLE_VALUE(uint8_t, group_id)

            void play(const Ts &...x) override
            {
                this->parent_->send_set_group(this->light_id_.value(x...), this->group_id_.value(x...));
            }
        };

        // fastcon.assign_members: write a group light's number into each of its member bulbs
        template <typename... Ts>
        class AssignMembersAction : public Action<Ts...>, public Parented<FastconController>
        {
        public:
            void set_group(light::LightState *group) { group_ = group; }

            void play(const Ts &...) override
            {
                if (this->group_ == nullptr)
                    this->parent_->assign_all_members();
                else
                    this->parent_->assign_members(this->group_);
            }

        protected:
            light::LightState *group_{nullptr};
        };

    } // namespace fastcon
} // namespace esphome
