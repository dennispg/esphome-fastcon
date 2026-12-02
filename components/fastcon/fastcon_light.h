#pragma once

#include <array>
#include <vector>
#include "esphome/core/component.h"
#include "esphome/components/light/light_output.h"
#include "esphome/components/light/light_state.h"
#ifdef USE_BINARY_SENSOR
#include "esphome/components/binary_sensor/binary_sensor.h"
#endif
#include "fastcon_controller.h"

namespace esphome
{
    namespace fastcon
    {
        enum class LightState
        {
            OFF,
            WARM_WHITE,
            RGB
        };

        // One of the bulbs' built-in effects (see FastconController::send_group_scene)
        struct FastconScene
        {
            bool flash{false};
            uint8_t speed{50};
            std::vector<uint8_t> steps;
        };

        class FastconLight : public Component, public light::LightOutput
        {
        public:
            FastconLight(uint8_t light_id) : light_id_(light_id) {}

            void setup() override;
            light::LightTraits get_traits() override;
            void write_state(light::LightState *state) override;
            void setup_state(light::LightState *state) override { state_ = state; }
            void set_controller(FastconController *controller);

            uint8_t get_light_id() const { return light_id_; }
            void set_slot(uint8_t slot) { slot_ = slot; }
            uint8_t get_slot() const { return slot_; }
            bool is_linked() const { return slot_ != 0 && light_id_ != 0; }
#ifdef USE_BINARY_SENSOR
            void set_linked_sensor(binary_sensor::BinarySensor *sensor) { linked_sensor_ = sensor; }
#endif
            void bind_slot(uint8_t light_id);
            void mirror_discovery_on();
            bool adopt_radio_state(uint8_t state);
            light::LightState *get_state() const { return state_; }
            // Which LEDs the bulb has, so Home Assistant only offers controls that do something
            void set_supports_rgb(bool supports) { supports_rgb_ = supports; }
            void set_supports_white(bool supports) { supports_white_ = supports; }
            void set_supports_color_temperature(bool supports) { supports_color_temperature_ = supports; }

            // ---- Group lights ----
            // Send one group broadcast to group_id instead of a single-bulb command
            void set_group_id(uint8_t group_id)
            {
                group_id_ = group_id;
                is_group_ = true;
            }
            // A single-bulb fastcon light whose entity follows this group's state
            void add_member(light::LightState *member);
            // Write this group's number into each declared member bulb (fastcon.assign_members)
            void assign_members();
            // A numbered group with declared members, i.e. something assign_members can write
            bool has_assignable_members() const { return is_group_ && group_id_ != 0 && !members_.empty(); }
            bool is_group() const { return is_group_; }

            // Built-in effects (group lights only), called by FastconSceneEffect. start_scene sends the
            // effect, and until stop_scene, steady-color writes are not sent (they would end it on the
            // bulbs). Turning off still goes out. ESPHome writes the state right after stopping an
            // effect, and that write sends the steady color again.
            void start_scene(const FastconScene *scene);
            void stop_scene(const FastconScene *scene);

            // ---- Single-bulb lights ----
            // Show a group command's result on this bulb's entity. light_data is what the group
            // command already delivered, so the write this causes is not sent again.
            void mirror(const light::LightColorValues &values, const std::vector<uint8_t> &light_data);

        protected:
            friend class FastconController;
            // Declared members, or every single-bulb light for group 0 with none declared
            const std::vector<FastconLight *> &get_members_() const;
            // Take values' color and brightness as what the bulb already shows (also for a light that is off)
            void remember_shown_(const light::LightColorValues &values);
            void remember_sent_(const std::vector<uint8_t> &light_data);
            // A full command whose color and brightness the bulb already shows becomes the short
            // "on + brightness" command, so a plain on/off never sends color, as with the brMesh app.
            // Dimming sends the full command, since some bulbs ignore the short command's brightness
            // (#22). A write that changes nothing at all (resent) is an explicit request, so it stays full.
            std::vector<uint8_t> drop_unchanged_color_(const std::vector<uint8_t> &light_data, bool resent);
            std::vector<uint8_t> get_member_ids_() const;
            void send_scene_();

            FastconController *controller_{nullptr};
            light::LightState *state_{nullptr};
            uint8_t light_id_;
            uint8_t slot_{0};
#ifdef USE_BINARY_SENSOR
            binary_sensor::BinarySensor *linked_sensor_{nullptr};
#endif
            bool supports_rgb_{true};
            bool supports_white_{true};
            bool supports_color_temperature_{true};

            bool is_group_{false};
            bool boot_write_pending_{true};
            uint8_t group_id_{0};
            std::vector<FastconLight *> members_;
            // The effect selected on this group light, and whether the bulbs are running it
            // (false after the group was turned off while the effect stayed selected)
            const FastconScene *scene_{nullptr};
            bool scene_sent_{false};

            std::vector<uint8_t> mirrored_data_;
            // Brightness (without the on/off bit) and color bytes (blue, red, green, warm, cold) the
            // bulb is believed to show; empty if unknown
            std::vector<uint8_t> shown_;
            // The first write is ESPHome restoring the saved state at boot
            bool baseline_pending_{true};
            // Full light data of the previous write, to recognise a write that changes nothing
            std::vector<uint8_t> last_written_;
        };
    } // namespace fastcon
} // namespace esphome
