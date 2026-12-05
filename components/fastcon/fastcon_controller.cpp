#include <algorithm>
#include <cmath>
#include <cstdio>
#include <memory>
#include <string>
#include "esphome/core/defines.h"
#ifdef USE_FASTCON_BRIDGE
#include "esphome/core/application.h"
#endif
#include "esphome/core/component_iterator.h"
#include "esphome/core/log.h"
#include "esphome/components/light/color_mode.h"
#include "fastcon_controller.h"
#include "fastcon_light.h"
#include "protocol.h"

namespace esphome
{
    namespace fastcon
    {
        static const char *const TAG = "fastcon.controller";

        bool FastconController::queueCommand(uint32_t light_id_, const std::vector<uint8_t> &data,
                                             std::function<void()> on_sent,
                                             const std::vector<uint8_t> &member_light_ids, bool changes_color,
                                             int32_t raw_seq)
        {
            std::lock_guard<std::mutex> lock(queue_mutex_);

            // Single-light transitions write on every loop. Preserve their queue positions
            // so the first configured light cannot continually jump ahead of the others.
            // Group broadcasts may overlap: replace those at the tail separately, keeping
            // the surviving groups in chronological order. The radio bridge's keys sit above
            // both group ranges and are replaced in place, like single lights.
            const bool group_key = (light_id_ >= GROUP_QUEUE_KEY && light_id_ < SET_GROUP_QUEUE_KEY) ||
                                   (light_id_ >= GROUP_ON_QUEUE_KEY && light_id_ < GROUP_ON_QUEUE_KEY + 0x10000);
            if (!group_key)
            {
                for (auto &cmd : queue_)
                {
                    if (cmd.light_id == light_id_)
                    {
                        // A transition write replaces its own pending command in place. Carry the
                        // failure budget across the replacement, so a persistently rejected start
                        // cannot get a fresh budget from every write and starve the other lights.
                        const uint8_t carried_rejections = cmd.start_rejections;
                        cmd = Command{light_id_, data, repeat_count_, std::move(on_sent), ++next_generation_,
                                      0, member_light_ids, changes_color, raw_seq};
                        cmd.start_rejections = carried_rejections;
                        ESP_LOGV(TAG, "Replaced pending command for light %u", (unsigned) light_id_);
                        return true;
                    }
                }
            }
            else
                queue_.erase(std::remove_if(queue_.begin(), queue_.end(),
                                            [&](const Command &cmd) { return cmd.light_id == light_id_; }),
                             queue_.end());

            if (queue_.size() >= max_queue_size_)
            {
                ESP_LOGW(TAG, "Command queue full (size=%u), dropping command for light %u",
                         (unsigned) queue_.size(), (unsigned) light_id_);
                return false;
            }

            queue_.push_back(Command{light_id_, data, repeat_count_, std::move(on_sent), ++next_generation_,
                                     0, member_light_ids, changes_color, raw_seq});
            ESP_LOGV(TAG, "Command queued, queue size: %u", (unsigned) queue_.size());
            return true;
        }

        bool FastconController::color_in_flight(uint8_t id, bool is_group,
                                                const std::vector<uint8_t> &member_light_ids) const
        {
            const uint32_t key = is_group ? GROUP_QUEUE_KEY + id : id;
            const auto contains = [](const std::vector<uint8_t> &ids, uint32_t target) {
                return std::find(ids.begin(), ids.end(), target) != ids.end();
            };
            const auto affects = [&](const Command &cmd) {
                if (!cmd.on_sent || !cmd.changes_color)
                    return false;
                if (cmd.light_id == key || cmd.light_id == GROUP_QUEUE_KEY || key == GROUP_QUEUE_KEY)
                    return true;
                if (contains(cmd.member_light_ids, key) || contains(member_light_ids, cmd.light_id))
                    return true;
                return std::any_of(member_light_ids.begin(), member_light_ids.end(),
                                   [&](uint8_t member) { return contains(cmd.member_light_ids, member); });
            };
            std::lock_guard<std::mutex> lock(queue_mutex_);
            if (active_command_pending_ && affects(active_command_))
                return true;
            return std::any_of(queue_.begin(), queue_.end(), affects);
        }

        void FastconController::retain_failed_command_(const Command &cmd)
        {
            // Remove the failed attempt's provisional repeat, but never a newer write.
            queue_.erase(std::remove_if(queue_.begin(), queue_.end(),
                                        [&](const Command &c) { return c.generation == cmd.generation; }),
                         queue_.end());
            // Exact-target supersession is intentional: a newer single does not replace a failed group (both send, group first); a newer group supersedes an in-flight single via active_command_superseded_.
            if (std::any_of(queue_.begin(), queue_.end(),
                            [&](const Command &c) { return c.light_id == cmd.light_id; }))
            {
                ESP_LOGW(TAG, "Dropping failed command for light %u superseded by a newer command", (unsigned) cmd.light_id);
                return;
            }
            if (cmd.start_rejections >= MAX_START_REJECTIONS)
            {
                // Drop rather than reorder: a later group may overlap this command.
                if (cmd.light_id >= GROUP_ON_QUEUE_KEY && cmd.light_id < GROUP_ON_QUEUE_KEY + 0x10000)
                {
                    const uint32_t group_id = cmd.light_id - GROUP_ON_QUEUE_KEY;
                    queue_.erase(std::remove_if(queue_.begin(), queue_.end(),
                                                [&](const Command &c) { return c.light_id == GROUP_QUEUE_KEY + group_id; }),
                                 queue_.end());
                    ESP_LOGW(TAG, "Dropping group %u effect pre-effect and its scene after repeated advertising start rejection",
                             (unsigned) group_id);
                }
                else
                    ESP_LOGW(TAG, "Dropping command for light %u after repeated advertising start rejection", (unsigned) cmd.light_id);
                this->report_dropped_(cmd);
                return;
            }
            if (queue_.size() >= max_queue_size_)
            {
                // Everything queued is newer; drop this failed front command rather than evicting a newer write.
                ESP_LOGW(TAG, "Command queue full (size=%u), dropping failed command for light %u",
                         (unsigned) queue_.size(), (unsigned) cmd.light_id);
                this->report_dropped_(cmd);
                return;
            }
            queue_.push_front(cmd);
        }

        void FastconController::report_dropped_(const Command &cmd)
        {
#ifdef USE_FASTCON_BRIDGE
            if (cmd.light_id >= RAW_QUEUE_KEY)
                this->report_sent_(cmd.light_id - RAW_QUEUE_KEY, cmd.raw_seq, false);
#else
            (void) cmd;
#endif
        }

        void FastconController::finish_active_command_()
        {
            if (!this->active_command_pending_ || !this->active_raw_done_ || !this->active_start_done_)
                return;
            if (!this->active_raw_ok_ || !this->active_start_ok_)
            {
                // Charge once per failed advertisement, even if both completions fail.
                ++this->active_command_.start_rejections;
                std::lock_guard<std::mutex> lock(queue_mutex_);
                if (!this->active_command_superseded_)
                    this->retain_failed_command_(this->active_command_);
                if (!this->active_raw_ok_)
                {
                    this->config_retry_pending_ = true;
                    this->config_retry_at_ = millis();
                }
                if (!this->active_start_ok_)
                    this->adv_state_ = AdvertiseState::IDLE;
            }
            else
            {
                // Rejection counts reset only after both completions succeed.
                this->active_command_.start_rejections = 0;
                if (this->active_on_sent_)
                    this->active_on_sent_();
            }
            this->active_on_sent_ = {};
            this->active_command_pending_ = false;
        }

        void FastconController::clear_queue()
        {
            std::lock_guard<std::mutex> lock(queue_mutex_);
            for (const auto &cmd : queue_)
                this->report_dropped_(cmd);
            queue_.clear();
        }

        bool FastconController::send_raw(uint32_t key, const std::vector<uint8_t> &payload, int32_t seq)
        {
            if (payload.empty() || payload.size() > MAX_PAYLOAD_SIZE)
            {
                ESP_LOGW(TAG, "Raw payload not sent: %u bytes, must be 1 to %u", (unsigned) payload.size(),
                         (unsigned) MAX_PAYLOAD_SIZE);
#ifdef USE_FASTCON_BRIDGE
                this->report_sent_(key, seq, false);
#endif
                return false;
            }
            if (key >= RAW_QUEUE_KEY)
            {
                ESP_LOGW(TAG, "Raw payload not sent: key %u is out of range", (unsigned) key);
#ifdef USE_FASTCON_BRIDGE
                this->report_sent_(key, seq, false);
#endif
                return false;
            }
            ESP_LOGD(TAG, "Raw payload, key %u: %u bytes", (unsigned) key, (unsigned) payload.size());
#ifdef USE_FASTCON_BRIDGE
            // Tell Home Assistant when the payload has gone out. With repeat_count the
            // callback runs for every repeat; only the first is reported.
            auto reported = std::make_shared<bool>(false);
            const bool queued = queueCommand(
                RAW_QUEUE_KEY + key, payload,
                [this, key, seq, reported]()
                {
                    if (*reported)
                        return;
                    *reported = true;
                    this->report_sent_(key, seq, true);
                },
                {}, true, seq);
            if (!queued)
                this->report_sent_(key, seq, false);
            return queued;
#else
            return queueCommand(RAW_QUEUE_KEY + key, payload, {}, {}, true, seq);
#endif
        }

#ifdef USE_FASTCON_BRIDGE
        static int hex_digit(char c)
        {
            if (c >= '0' && c <= '9')
                return c - '0';
            if (c >= 'a' && c <= 'f')
                return c - 'a' + 10;
            if (c >= 'A' && c <= 'F')
                return c - 'A' + 10;
            return -1;
        }

        void FastconController::on_bridge_send_raw_(int32_t key, std::string data, int32_t seq)
        {
            // Whatever is refused here is reported as dropped, so the caller isn't left waiting
            if (key < 0)
            {
                ESP_LOGW(TAG, "fastcon_send_raw: key %d must not be negative", (int) key);
                this->report_sent_(key, seq, false);
                return;
            }
            if (data.size() % 2 != 0 || data.size() > MAX_PAYLOAD_SIZE * 2)
            {
                ESP_LOGW(TAG, "fastcon_send_raw: data must be 1 to %u bytes as hex, got %u characters",
                         (unsigned) MAX_PAYLOAD_SIZE, (unsigned) data.size());
                this->report_sent_(key, seq, false);
                return;
            }
            std::vector<uint8_t> payload(data.size() / 2);
            for (size_t i = 0; i < payload.size(); i++)
            {
                const int high = hex_digit(data[2 * i]);
                const int low = hex_digit(data[2 * i + 1]);
                if (high < 0 || low < 0)
                {
                    ESP_LOGW(TAG, "fastcon_send_raw: data is not hex");
                    this->report_sent_(key, seq, false);
                    return;
                }
                payload[i] = static_cast<uint8_t>((high << 4) | low);
            }
            this->send_raw(static_cast<uint32_t>(key), payload, seq);
        }

        void FastconController::report_sent_(int64_t key, int32_t seq, bool sent)
        {
            // Only the newest results matter to the caller
            if (this->sent_queue_.size() >= MAX_SENT_REPORTS)
                this->sent_queue_.pop_front();
            this->sent_queue_.push_back(SentReport{key, seq, sent});
        }

        void FastconController::on_bridge_describe_(int32_t request)
        {
            // A second request must not wipe out the answer the first is still waiting for,
            // so its answer is queued behind. Bounded, so repeated calls can't fill memory.
            if (this->describe_requests_ >= MAX_DESCRIBE_REQUESTS)
            {
                ESP_LOGW(TAG, "fastcon_describe: %u requests are still being answered, ignoring request %d",
                         (unsigned) this->describe_requests_, (int) request);
                return;
            }
            this->describe_requests_++;
            const std::string request_text = std::to_string(request);
            auto flag = [](bool value)
            { return std::string(value ? "1" : "0"); };
            // What a light and a group have in common
            auto describe = [&](const char *type, FastconLight *light)
            {
                return std::map<std::string, std::string>{
                    {"request", request_text},
                    {"type", type},
                    {"name", light->get_describe_name()},
                    {"rgb", flag(light->get_supports_rgb())},
                    {"white", flag(light->get_supports_white())},
                    {"color_temperature", flag(light->get_supports_color_temperature())},
                };
            };

            for (auto *light : this->lights_)
            {
                auto event = describe("light", light);
                event["light_id"] = std::to_string(light->get_light_id());
                this->describe_queue_.push_back(std::move(event));
            }
            for (auto *group : this->groups_)
            {
                const std::string group_id = std::to_string(group->get_group_id());
                std::string members;
                for (auto *member : group->get_declared_members())
                {
                    if (!members.empty())
                        members += ",";
                    members += std::to_string(member->get_light_id());
                }
                auto event = describe("group", group);
                event["group_id"] = group_id;
                event["members"] = members;
                this->describe_queue_.push_back(std::move(event));

                for (const auto &scene : group->get_described_scenes())
                {
                    this->describe_queue_.push_back({
                        {"request", request_text},
                        {"type", "effect"},
                        {"group_id", group_id},
                        {"name", scene.name},
                        {"mode", scene.flash ? "flash" : "fade"},
                        {"speed", std::to_string(scene.speed)},
                        // One step per byte, as hex
                        {"steps", vector_to_hex_string(scene.steps)},
                    });
                }
            }
            std::map<std::string, std::string> done{
                {"request", request_text},
                {"type", "done"},
                {"lights", std::to_string(this->lights_.size())},
                {"groups", std::to_string(this->groups_.size())},
                {"protocol", std::to_string(BRIDGE_PROTOCOL)},
            };
            // The key the lights above are controlled with, so Home Assistant can take them
            // over without it being typed in again. It goes to whoever can call this action,
            // which is whoever can already control these lights through this device.
            if (this->has_mesh_key_)
                done["mesh_key"] = vector_to_hex_string(
                    std::vector<uint8_t>(this->mesh_key_.begin(), this->mesh_key_.end()));
            this->describe_queue_.push_back(std::move(done));
            ESP_LOGD(TAG, "Describing %u lights and %u groups", (unsigned) this->lights_.size(),
                     (unsigned) this->groups_.size());
        }
#endif

#ifdef USE_FASTCON_BRIDGE_RX
        void FastconController::on_bridge_listen_(int32_t seconds)
        {
            if (seconds < 1)
            {
                ESP_LOGW(TAG, "fastcon_listen: seconds must be 1 to %u, got %d", (unsigned) MAX_LISTEN_SECONDS,
                         (int) seconds);
                return;
            }
            if (static_cast<uint32_t>(seconds) > MAX_LISTEN_SECONDS)
                ESP_LOGW(TAG, "fastcon_listen: %d s is more than the longest window, listening for %u s",
                         (int) seconds, (unsigned) MAX_LISTEN_SECONDS);
            this->listen(static_cast<uint32_t>(seconds));
        }

        void FastconController::listen(uint32_t seconds)
        {
            seconds = std::clamp<uint32_t>(seconds, 1, MAX_LISTEN_SECONDS);
            if (!this->listening_)
            {
                // A scan the last window still owes a stop is this window's to stop instead
                this->listen_started_scan_ = this->listen_stop_owed_;
                this->listen_stop_owed_ = false;
                this->reported_.fill(Reported{});
            }
            this->listening_ = true;
            this->listen_start_ = millis();
            this->listen_duration_ = seconds * 1000;
            ESP_LOGD(TAG, "Listening for %u s", (unsigned) seconds);
        }

        void FastconController::listen_loop_(uint32_t now)
        {
            if (!this->listening_ && !this->listen_stop_owed_)
                return;

            const auto scanner = this->parent_->get_scanner_state();
            if (!this->listening_)
            {
                // The window closed while its scan was still starting. Stop it as soon as it
                // runs, or it would go on for the tracker's whole scan duration and get in
                // the way of sending.
                if (scanner == esp32_ble_tracker::ScannerState::RUNNING)
                    this->parent_->stop_scan();
                if (scanner == esp32_ble_tracker::ScannerState::RUNNING ||
                    scanner == esp32_ble_tracker::ScannerState::IDLE)
                    this->listen_stop_owed_ = false;
                return;
            }
            if (now - this->listen_start_ >= this->listen_duration_)
            {
                this->listening_ = false;
                // Only a scan this window started is stopped: stop_scan() also turns off the
                // tracker's continuous scanning
                if (this->listen_started_scan_)
                {
                    if (scanner == esp32_ble_tracker::ScannerState::RUNNING)
                        this->parent_->stop_scan();
                    else if (scanner != esp32_ble_tracker::ScannerState::IDLE)
                        this->listen_stop_owed_ = true;
                }
                ESP_LOGD(TAG, "Listen window closed");
                return;
            }

            // Start a scan, and start another if one ends before the window does
            if (this->listen_manages_scan_ && scanner == esp32_ble_tracker::ScannerState::IDLE)
            {
                this->parent_->start_scan();
                this->listen_started_scan_ = true;
            }
        }

        bool FastconController::parse_device(const esp32_ble_tracker::ESPBTDevice &device)
        {
            if (!this->listening_)
                return false;

            bool reported = false;
            for (const auto &entry : device.get_manufacturer_datas())
            {
                const esp_bt_uuid_t uuid = entry.uuid.get_uuid();
                if (uuid.len != ESP_UUID_LEN_16 || uuid.uuid.uuid16 != MANUFACTURER_DATA_ID || entry.data.empty())
                    continue;
                reported = true;

                // FNV-1a over the sender and the payload, to skip repeats of what was just reported
                const uint64_t address = device.address_uint64();
                uint32_t hash = 2166136261UL;
                for (int shift = 0; shift < 48; shift += 8)
                    hash = (hash ^ static_cast<uint8_t>(address >> shift)) * 16777619UL;
                for (const uint8_t byte : entry.data)
                    hash = (hash ^ byte) * 16777619UL;
                // 0 marks an unused slot
                if (hash == 0)
                    hash = 1;

                const uint32_t now = millis();
                const bool repeat = std::any_of(this->reported_.begin(), this->reported_.end(),
                                                [&](const Reported &r)
                                                { return r.hash == hash && now - r.at < REPORT_REPEAT_MS; });
                if (repeat)
                    continue;
                this->reported_[this->reported_next_] = Reported{hash, now};
                this->reported_next_ = (this->reported_next_ + 1) % this->reported_.size();

                char mac[18];
                snprintf(mac, sizeof(mac), "%02X:%02X:%02X:%02X:%02X:%02X", (unsigned) ((address >> 40) & 0xFF),
                         (unsigned) ((address >> 32) & 0xFF), (unsigned) ((address >> 24) & 0xFF),
                         (unsigned) ((address >> 16) & 0xFF), (unsigned) ((address >> 8) & 0xFF),
                         (unsigned) (address & 0xFF));
                std::string hex;
                hex.reserve(entry.data.size() * 2);
                for (const uint8_t byte : entry.data)
                {
                    char pair[3];
                    snprintf(pair, sizeof(pair), "%02x", byte);
                    hex += pair;
                }
                ESP_LOGD(TAG, "Heard %s (%d dBm): %s", mac, device.get_rssi(), hex.c_str());
                // With nobody connected the event would only log a warning
                if (!this->is_connected())
                    continue;
                this->fire_homeassistant_event("esphome.fastcon_advertisement",
                                               {
                                                   {"device", std::string(App.get_name().c_str())},
                                                   {"mac", mac},
                                                   {"rssi", std::to_string(device.get_rssi())},
                                                   {"data", hex},
                                               });
            }
            return reported;
        }
#endif

        void FastconController::setup()
        {
            ESP_LOGCONFIG(TAG, "Setting up Fastcon BLE Controller...");
            ESP_LOGCONFIG(TAG, "  Advertisement interval: %d-%d", this->adv_interval_min_, this->adv_interval_max_);
            ESP_LOGCONFIG(TAG, "  Advertisement duration: %dms", this->adv_duration_);
            ESP_LOGCONFIG(TAG, "  Advertisement gap: %dms", this->adv_gap_);
            ESP_LOGCONFIG(TAG, "  Sends per command: %d", this->repeat_count_);
            if (this->has_tx_power_)
            {
                ESP_LOGCONFIG(TAG, "  TX power level: %d", (int) this->tx_power_);
            }
            else
            {
                ESP_LOGCONFIG(TAG, "  TX power: Bluetooth stack default (level %d)",
                              (int) esp_ble_tx_power_get(ESP_BLE_PWR_TYPE_ADV));
            }
#ifdef USE_FASTCON_BRIDGE
            this->register_service(&FastconController::on_bridge_send_raw_, "fastcon_send_raw",
                                   {"key", "data", "seq"});
            this->register_service(&FastconController::on_bridge_describe_, "fastcon_describe", {"request"});
            ESP_LOGCONFIG(TAG, "  Radio bridge: on (actions fastcon_send_raw, fastcon_describe)");
#endif
#ifdef USE_FASTCON_BRIDGE_RX
            this->register_service(&FastconController::on_bridge_listen_, "fastcon_listen", {"seconds"});
            ESP_LOGCONFIG(TAG, "  Radio bridge receive: on (action fastcon_listen, event esphome.fastcon_advertisement)");
#endif
        }

        void FastconController::gap_event_handler(esp_gap_ble_cb_event_t event, esp_ble_gap_cb_param_t *param)
        {
            switch (event)
            {
            case ESP_GAP_BLE_ADV_DATA_RAW_SET_COMPLETE_EVT:
                if (param->adv_data_raw_cmpl.status != ESP_BT_STATUS_SUCCESS)
                {
                    ESP_LOGW(TAG, "Bluetooth controller rejected the advertising data (status %d)",
                             (int) param->adv_data_raw_cmpl.status);
                }
                if (this->active_command_pending_)
                {
                    this->active_raw_done_ = true;
                    this->active_raw_ok_ = param->adv_data_raw_cmpl.status == ESP_BT_STATUS_SUCCESS;
                    this->finish_active_command_();
                }
                break;
            case ESP_GAP_BLE_ADV_START_COMPLETE_EVT:
                if (param->adv_start_cmpl.status != ESP_BT_STATUS_SUCCESS)
                {
                    ESP_LOGW(TAG, "Bluetooth controller failed to start advertising (status %d)",
                             (int) param->adv_start_cmpl.status);
                }
                else
                    ESP_LOGV(TAG, "Bluetooth controller confirmed advertising started");
                if (this->active_command_pending_ && !this->active_start_done_)
                {
                    this->active_start_done_ = true;
                    this->active_start_ok_ = param->adv_start_cmpl.status == ESP_BT_STATUS_SUCCESS;
                    if (!this->active_start_ok_)
                    {
                        this->config_retry_pending_ = true;
                        this->config_retry_at_ = millis();
                    }
                    this->finish_active_command_();
                }
                break;
            case ESP_GAP_BLE_ADV_STOP_COMPLETE_EVT:
                if (this->adv_state_ != AdvertiseState::STOPPING)
                    break;
                if (param->adv_stop_cmpl.status != ESP_BT_STATUS_SUCCESS)
                {
                    ESP_LOGW(TAG, "Bluetooth controller failed to stop advertising (status %d)",
                             (int) param->adv_stop_cmpl.status);
                    this->stop_attempt_at_ = millis();
                }
                else
                {
                    // The advertisement window is over, so any completions it owes are moot.
                    // Force-finish a still-pending command so a lost raw/start event cannot
                    // wedge the queue; the missing confirmation counts as a rejection, which
                    // keeps repeated losses bounded by the same cap as explicit failures.
                    if (this->active_command_pending_)
                    {
                        ESP_LOGW(TAG, "Advertising stopped without full completion; assuming the command did not take");
                        this->active_raw_done_ = true;
                        this->active_start_done_ = true;
                        this->finish_active_command_();
                    }
                    this->stop_attempts_ = 0;
                    this->adv_state_ = AdvertiseState::GAP;
                    this->state_start_time_ = millis();
                }
                break;
            default:
                break;
            }
        }

        void FastconController::loop()
        {
            const uint32_t now = millis();

#ifdef USE_FASTCON_BRIDGE
            if (!this->is_connected())
            {
                // Nobody to tell: an event fired now would only log a warning, and whoever
                // connects next did not ask for these
                this->describe_queue_.clear();
                this->describe_requests_ = 0;
                this->sent_queue_.clear();
            }
            if (!this->describe_queue_.empty())
            {
                const auto &event = this->describe_queue_.front();
                const auto type = event.find("type");
                if (type != event.end() && type->second == "done" && this->describe_requests_ > 0)
                    this->describe_requests_--;
                this->fire_homeassistant_event("esphome.fastcon_config", event);
                this->describe_queue_.pop_front();
            }
            // A few per loop, so a burst doesn't crowd the API connection
            for (uint8_t i = 0; i < 4 && !this->sent_queue_.empty(); i++)
            {
                const auto report = this->sent_queue_.front();
                this->sent_queue_.pop_front();
                this->fire_homeassistant_event("esphome.fastcon_sent",
                                               {
                                                   {"device", std::string(App.get_name().c_str())},
                                                   {"key", std::to_string(report.key)},
                                                   {"seq", std::to_string(report.seq)},
                                                   {"result", report.sent ? "sent" : "dropped"},
                                                   {"protocol", std::to_string(BRIDGE_PROTOCOL)},
                                               });
            }
#endif

#ifdef USE_FASTCON_BRIDGE_RX
            this->listen_loop_(now);
#endif

            switch (adv_state_)
            {
            case AdvertiseState::IDLE:
            {
                // A synchronously rejected start never reaches the stop handler. Bound
                // its outstanding raw-set completion here instead of waiting forever.
                if (this->active_command_pending_ && this->active_start_done_ && !this->active_start_ok_ &&
                    now - this->state_start_time_ >= RAW_COMPLETION_TIMEOUT_MS)
                {
                    ESP_LOGW(TAG, "Raw advertising data completion timed out after rejected start");
                    this->active_raw_done_ = true;
                    this->active_raw_ok_ = false;
                    this->finish_active_command_();
                }
                if (this->active_command_pending_ ||
                    (this->config_retry_pending_ && now - this->config_retry_at_ < CONFIG_RETRY_MS))
                    return;
                this->config_retry_pending_ = false;
                std::unique_lock<std::mutex> lock(queue_mutex_);
                if (queue_.empty())
                    return;

                Command cmd = queue_.front();
                queue_.pop_front();

                // Send each command repeat_count_ times, round-robin with the other
                // lights, so a bulb that misses one broadcast catches the next. A repeat is only
                // re-queued if no newer command for the same light has arrived meanwhile.
                if (cmd.sends_left > 1)
                {
                    bool newer_waiting = std::any_of(queue_.begin(), queue_.end(),
                                                     [&](const Command &c)
                                                     { return c.light_id == cmd.light_id; });
                    if (!newer_waiting)
                    {
                        Command again = cmd;
                        again.sends_left--;
                        again.start_rejections = 0;
                        queue_.push_back(again);
                    }
                }

                esp_ble_adv_params_t adv_params = {
                    .adv_int_min = adv_interval_min_,
                    .adv_int_max = adv_interval_max_,
                    .adv_type = ADV_TYPE_NONCONN_IND,
                    .own_addr_type = BLE_ADDR_TYPE_PUBLIC,
                    .peer_addr = {0x00, 0x00, 0x00, 0x00, 0x00, 0x00},
                    .peer_addr_type = BLE_ADDR_TYPE_PUBLIC,
                    .channel_map = ADV_CHNL_ALL,
                    .adv_filter_policy = ADV_FILTER_ALLOW_SCAN_ANY_CON_ANY,
                };

                // Applied on first use rather than in setup(), so the Bluetooth stack is certainly up
                if (this->has_tx_power_ && !this->tx_power_applied_)
                {
                    esp_err_t power_err = esp_ble_tx_power_set(ESP_BLE_PWR_TYPE_ADV, this->tx_power_);
                    if (power_err != ESP_OK)
                    {
                        ESP_LOGW(TAG, "Setting advertising TX power failed: %s", esp_err_to_name(power_err));
                    }
                    else
                    {
                        ESP_LOGD(TAG, "Advertising TX power set (level %d)", (int) this->tx_power_);
                    }
                    this->tx_power_applied_ = true;
                }

                uint8_t adv_data_raw[31] = {0};
                uint8_t adv_data_len = 0;

                // Add flags
                adv_data_raw[adv_data_len++] = 2;
                adv_data_raw[adv_data_len++] = ESP_BLE_AD_TYPE_FLAG;
                adv_data_raw[adv_data_len++] = ESP_BLE_ADV_FLAG_BREDR_NOT_SPT | ESP_BLE_ADV_FLAG_GEN_DISC;

                // Add manufacturer data
                adv_data_raw[adv_data_len++] = cmd.data.size() + 2;
                adv_data_raw[adv_data_len++] = ESP_BLE_AD_MANUFACTURER_SPECIFIC_TYPE;
                adv_data_raw[adv_data_len++] = MANUFACTURER_DATA_ID & 0xFF;
                adv_data_raw[adv_data_len++] = (MANUFACTURER_DATA_ID >> 8) & 0xFF;

                memcpy(&adv_data_raw[adv_data_len], cmd.data.data(), cmd.data.size());
                adv_data_len += cmd.data.size();

                this->active_command_ = cmd;
                this->active_command_pending_ = true;
                this->active_command_superseded_ = false;
                this->active_on_sent_ = cmd.on_sent;
                this->active_raw_done_ = false;
                this->active_raw_ok_ = false;
                this->active_start_done_ = false;
                this->active_start_ok_ = false;
                esp_err_t err = esp_ble_gap_config_adv_data_raw(adv_data_raw, adv_data_len);
                if (err != ESP_OK)
                {
                    ESP_LOGW(TAG, "Error setting raw advertisement data (err=%d): %s", err, esp_err_to_name(err));
                    this->active_command_pending_ = false;
                    this->active_on_sent_ = {};
                    ++cmd.start_rejections;
                    this->retain_failed_command_(cmd);
                    this->config_retry_pending_ = true;
                    this->config_retry_at_ = now;
                    return;
                }

                adv_state_ = AdvertiseState::ADVERTISING;
                state_start_time_ = now;
                err = esp_ble_gap_start_advertising(&adv_params);
                if (err != ESP_OK)
                {
                    this->config_retry_pending_ = true;
                    this->config_retry_at_ = now;
                    this->active_start_done_ = true;
                    this->active_start_ok_ = false;
                    this->adv_state_ = AdvertiseState::IDLE;
                    ESP_LOGW(TAG, "Error starting advertisement (err=%d): %s", err, esp_err_to_name(err));
                    lock.unlock();
                    this->finish_active_command_();
                    return;
                }

                ESP_LOGV(TAG, "Started advertising for light %u (%d sends left)", (unsigned) cmd.light_id, cmd.sends_left - 1);
                break;
            }

            case AdvertiseState::ADVERTISING:
            {
                if (now - state_start_time_ >= this->adv_duration_)
                {
                    stop_attempt_at_ = now;
                    // Count rejected requests as well as unconfirmed accepted ones.
                    // Otherwise a synchronously rejected stop never reaches the cap.
                    adv_state_ = AdvertiseState::STOPPING;
                    stop_attempts_ = 1;
                    const esp_err_t err = esp_ble_gap_stop_advertising();
                    if (err != ESP_OK)
                    {
                        ESP_LOGW(TAG, "Error stopping advertisement (err=%d): %s", err, esp_err_to_name(err));
                        break;
                    }
                }
                break;
            }

            case AdvertiseState::STOPPING:
            {
                if (now - stop_attempt_at_ < STOP_RETRY_MS)
                    break;
                if (stop_attempts_ >= STOP_MAX_ATTEMPTS)
                {
                    ESP_LOGW(TAG, "Advertising stop unconfirmed after %u attempts; assuming idle", (unsigned) stop_attempts_);
                    // As in the stop handler: a command still waiting for a completion won't get
                    // one now. Left pending, it would keep IDLE from ever sending again.
                    if (this->active_command_pending_)
                    {
                        this->active_raw_done_ = true;
                        this->active_start_done_ = true;
                        this->finish_active_command_();
                    }
                    adv_state_ = AdvertiseState::GAP;
                    state_start_time_ = now;
                    break;
                }
                stop_attempt_at_ = now;
                ++stop_attempts_;
                const esp_err_t err = esp_ble_gap_stop_advertising();
                if (err != ESP_OK)
                {
                    ESP_LOGW(TAG, "Error stopping advertisement (err=%d): %s", err, esp_err_to_name(err));
                }
                break;
            }

            case AdvertiseState::GAP:
            {
                if (now - state_start_time_ >= adv_gap_)
                {
                    adv_state_ = AdvertiseState::IDLE;
                    ESP_LOGV(TAG, "Gap period complete");
                }
                break;
            }
            }
        }

        std::vector<uint8_t> FastconController::get_light_data(const light::LightColorValues &values)
        {
            std::vector<uint8_t> light_data = {
                0, // 0 - On/Off Bit + 7-bit Brightness
                0, // 1 - Blue byte
                0, // 2 - Red byte
                0, // 3 - Green byte
                0, // 4 - Warm byte
                0  // 5 - Cold byte
            };

            bool is_on = values.is_on();
            if (!is_on)
            {
                return std::vector<uint8_t>({0x00});
            }

            // At least 1, so "on" never goes out as brightness 0
            const int brightness = std::clamp(static_cast<int>(std::lround(values.get_brightness() * 127.0f)), 1, 127);
            const uint8_t on_brightness = 0x80 | static_cast<uint8_t>(brightness);
            light_data[0] = on_brightness;

            auto color_mode = values.get_color_mode();
            auto has = [&](light::ColorCapability cap)
            { return (static_cast<uint8_t>(color_mode) & static_cast<uint8_t>(cap)) != 0; };
            const bool has_rgb = has(light::ColorCapability::RGB);
            const bool has_cold_warm = has(light::ColorCapability::COLD_WARM_WHITE);
            const bool has_temp = has(light::ColorCapability::COLOR_TEMPERATURE);
            const bool has_white = has(light::ColorCapability::WHITE);

            if (!has_rgb && !has_cold_warm && !has_temp)
            {
                if (has_white)
                {
                    // White mode switches the bulb to its white LEDs. This is the
                    // payload noted in the original TODO, captured from the app (ff0000007f7f), at the requested brightness.
                    // (Sending only the brightness byte, without the "on" bit, would leave the bulb off.)
                    light_data[4] = 0x7f;
                    light_data[5] = 0x7f;
                    return light_data;
                }
                // No color chosen yet (e.g. a plain "turn on" after the controller
                // restarted). Send the short "on + brightness" command so the bulb keeps its own
                // last color. Sending every color channel as 0 here would light the bulb "black".
                return std::vector<uint8_t>({on_brightness});
            }

            if (has_rgb)
            {
                light_data[1] = static_cast<uint8_t>(values.get_blue() * 255.0f);
                light_data[2] = static_cast<uint8_t>(values.get_red() * 255.0f);
                light_data[3] = static_cast<uint8_t>(values.get_green() * 255.0f);
            }

            if (has_cold_warm)
            {
                light_data[4] = static_cast<uint8_t>(values.get_warm_white() * 255.0f);
                light_data[5] = static_cast<uint8_t>(values.get_cold_white() * 255.0f);
            }

            if (has_temp)
            {
                float temperature = values.get_color_temperature();
                if (temperature < 153)
                {
                    light_data[4] = 0xff;
                    light_data[5] = 0x00;
                }
                else if (temperature > 500)
                {
                    light_data[4] = 0x00;
                    light_data[5] = 0xff;
                }
                else
                {
                    // Linear interpolation between (153, 0xff) and (500, 0x00)
                    light_data[4] = (uint8_t)(((500 - temperature) * 255.0f + (temperature - 153) * 0x00) / (500 - 153));
                    light_data[5] = (uint8_t)(((temperature - 153) * 255.0f + (500 - temperature) * 0x00) / (500 - 153));
                }
            }

            return light_data;
        }

        std::vector<uint8_t> FastconController::single_control(uint32_t light_id_, const std::vector<uint8_t> &light_data)
        {
            std::vector<uint8_t> result_data(12);

            result_data[0] = 2 | (((0xfffffff & (light_data.size() + 1)) << 4));
            result_data[1] = light_id_;
            std::copy(light_data.begin(), light_data.end(), result_data.begin() + 2);

            // Verbose only; the string must stay alive while it's logged
            ESP_LOGV(TAG, "Inner Payload (%u bytes): %s", (unsigned) result_data.size(), vector_to_hex_string(result_data).c_str());

            return this->generate_command(5, light_id_, result_data, true);
        }

        std::vector<uint8_t> FastconController::generate_command(uint8_t n, uint32_t light_id_, const std::vector<uint8_t> &data, bool forward)
        {
            static uint8_t sequence = 0;

            // Create command body with header
            std::vector<uint8_t> body(data.size() + 4);
            uint8_t i2 = (light_id_ / 256);

            // Construct header
            body[0] = (i2 & 0b1111) | ((n & 0b111) << 4) | (forward ? 0x80 : 0);
            body[1] = sequence++; // Use and increment sequence number
            if (sequence >= 255)
                sequence = 1;

            body[2] = this->mesh_key_[3]; // Safe key

            // Copy data
            std::copy(data.begin(), data.end(), body.begin() + 4);

            // Calculate checksum
            uint8_t checksum = 0;
            for (size_t i = 0; i < body.size(); i++)
            {
                if (i != 3)
                {
                    checksum = checksum + body[i];
                }
            }
            body[3] = checksum;

            // Encrypt header and data
            for (size_t i = 0; i < 4; i++)
            {
                body[i] = DEFAULT_ENCRYPT_KEY[i & 3] ^ body[i];
            }

            for (size_t i = 0; i < data.size(); i++)
            {
                body[4 + i] = this->mesh_key_[i & 3] ^ body[4 + i];
            }

            // Prepare the final payload with RF protocol formatting
            std::vector<uint8_t> addr = {DEFAULT_BLE_FASTCON_ADDRESS.begin(), DEFAULT_BLE_FASTCON_ADDRESS.end()};
            return prepare_payload(addr, body);
        }

        void FastconController::drop_queued_(const std::vector<uint8_t> &light_ids, std::initializer_list<uint32_t> keys)
        {
            std::lock_guard<std::mutex> lock(queue_mutex_);
            if (active_command_pending_ &&
                (std::find(keys.begin(), keys.end(), active_command_.light_id) != keys.end() ||
                 std::find(light_ids.begin(), light_ids.end(), active_command_.light_id) != light_ids.end()))
                active_command_superseded_ = true;
            queue_.erase(std::remove_if(queue_.begin(), queue_.end(),
                                        [&](const Command &c)
                                        {
                                            return std::find(keys.begin(), keys.end(), c.light_id) != keys.end() ||
                                                   std::find(light_ids.begin(), light_ids.end(), c.light_id) != light_ids.end();
                                        }),
                         queue_.end());
        }

        // ---- Group control and built-in effects, decoded from the BRmesh app's Broadlink library
        // (package_broadcast_control, package_groupId_scene_control, package_device_groupId). All use
        // command type 5 and the same packet format as single control; only the inner payload differs.

        bool FastconController::send_group(uint8_t group_id, const std::vector<uint8_t> &light_data,
                                           const std::vector<uint8_t> &member_light_ids, std::function<void()> on_sent)
        {
            // inner: ((len+3)<<4)|3, device type 0xA82A (lights, little-endian), group id, light data
            std::vector<uint8_t> inner(12, 0);
            inner[0] = static_cast<uint8_t>(((light_data.size() + 3) << 4) | 3);
            inner[1] = 0x2A;
            inner[2] = 0xA8;
            inner[3] = group_id;
            std::copy(light_data.begin(), light_data.end(), inner.begin() + 4);
            ESP_LOGD(TAG, "Group %u: %s", group_id, vector_to_hex_string(light_data).c_str());

            // The group command supersedes anything still queued for its members (including pending
            // repeats), so an older single-bulb command can't go out after it and undo it. Likewise a
            // pending "on" from starting an effect on this group, which would follow this command.
            drop_queued_(member_light_ids, {GROUP_ON_QUEUE_KEY + group_id});
            return queueCommand(GROUP_QUEUE_KEY + group_id, generate_command(5, 0, inner, true),
                                std::move(on_sent), member_light_ids, light_data.size() == 6);
        }

        bool FastconController::send_group_scene(uint8_t group_id, bool flash, uint8_t speed, std::vector<uint8_t> steps,
                                                 const std::vector<uint8_t> &member_light_ids)
        {
            if (steps.empty())
                return false;
            if (steps.size() > 9)
                steps.resize(9);
            const int s = std::clamp(static_cast<int>(speed), 1, 100);
            // Speed in jiffies (1/64 s). The app's flash speed is 200 - 2*(slider-1); fade uses the
            // slider value directly, inverted here so higher is faster for both.
            const uint8_t jiffies = static_cast<uint8_t>(flash ? 200 - 2 * (s - 1) : 101 - s);
            // Mode bit, plus the "grayscale" bit the app always sets, on the first step
            steps[0] |= (flash ? 0x80 : 0x00) | 0x40;

            // inner: ((k+2)<<4)|0x0C, group id, speed, then the k steps
            std::vector<uint8_t> inner(12, 0);
            inner[0] = static_cast<uint8_t>(((steps.size() + 2) << 4) | 0x0C);
            inner[1] = group_id;
            inner[2] = jiffies;
            std::copy(steps.begin(), steps.end(), inner.begin() + 3);
            ESP_LOGD(TAG, "Group %u effect: %s, %u steps, %u jiffies: %s", group_id, flash ? "flash" : "fade",
                     (unsigned) steps.size(), jiffies, vector_to_hex_string(inner).c_str());

            // Make sure the bulbs are on first: a group command with 1 byte of light data, on at full
            // brightness, which keeps their color.
            std::vector<uint8_t> on(12, 0);
            on[0] = 0x43; // ((1+3)<<4)|3
            on[1] = 0x2A;
            on[2] = 0xA8;
            on[3] = group_id;
            on[4] = 0xFF;

            // Clear this group's slots before queueing, so the "on" always goes out ahead of the effect
            // (a pending steady command would otherwise be replaced in place, ahead of a newly queued
            // "on"). With round-robin repeats the effect is still the last thing sent.
            auto on_data = generate_command(5, 0, on, true);
            auto scene_data = generate_command(5, 0, inner, true);
            std::lock_guard<std::mutex> lock(queue_mutex_);
            const auto superseded = [&](const Command &c) {
                return c.light_id == GROUP_QUEUE_KEY + group_id || c.light_id == GROUP_ON_QUEUE_KEY + group_id ||
                       std::find(member_light_ids.begin(), member_light_ids.end(), c.light_id) != member_light_ids.end();
            };
            const auto retained = queue_.size() - std::count_if(queue_.begin(), queue_.end(), superseded);
            if (max_queue_size_ < 2 || retained > max_queue_size_ - 2)
            {
                ESP_LOGW(TAG, "Command queue full, dropping group %u effect", group_id);
                return false;
            }
            if (active_command_pending_ && superseded(active_command_))
                active_command_superseded_ = true;
            queue_.erase(std::remove_if(queue_.begin(), queue_.end(), superseded), queue_.end());
            queue_.push_back(Command{GROUP_ON_QUEUE_KEY + group_id, std::move(on_data), repeat_count_, {}, ++next_generation_});
            queue_.push_back(Command{GROUP_QUEUE_KEY + group_id, std::move(scene_data), repeat_count_, {}, ++next_generation_});
            return true;
        }

        void FastconController::send_set_group(uint8_t light_id, uint8_t group_id)
        {
            // inner: 0x21, bulb address, group id. Sent without the forward bit, as the app does.
            std::vector<uint8_t> inner(12, 0);
            inner[0] = 0x21;
            inner[1] = light_id;
            inner[2] = group_id;
            ESP_LOGI(TAG, "Writing group %u into light %u", group_id, light_id);
            queueCommand(SET_GROUP_QUEUE_KEY + light_id, generate_command(5, light_id, inner, false));
        }

        void FastconController::assign_members(light::LightState *group)
        {
            for (auto *candidate : this->groups_)
            {
                if (candidate->get_state() == group)
                {
                    candidate->assign_members();
                    return;
                }
            }
            ESP_LOGE(TAG, "assign_members: '%s' is not a fastcon group light", group->get_name().c_str());
        }

        void FastconController::assign_all_members()
        {
            size_t assigned = 0;
            for (auto *group : this->groups_)
            {
                if (group->has_assignable_members())
                {
                    group->assign_members();
                    assigned++;
                }
            }
            if (assigned == 0)
            {
                ESP_LOGW(TAG, "assign_members: no group lights with members to assign");
            }
        }
    } // namespace fastcon
} // namespace esphome
