#pragma once

#include <cstdint>

#ifdef USE_FASTCON_DISCOVERY
#include "esphome/components/button/button.h"
#include "esphome/components/text_sensor/text_sensor.h"
#endif
#include "esphome/core/component.h"

#ifdef USE_FASTCON_DISCOVERY
namespace esphome
{
    namespace fastcon
    {
        class FastconController;

        // Record changes push the sensors immediately through the controller's
        // save hook; this re-derivation is only the slow fallback.
        static constexpr uint32_t FASTCON_ENTITY_POLL_MS = 60000;

        /// One line per recorded bulb: light number, MAC, claimed/pending status.
        /// Empty state when the record holds no bulbs.
        class FastconMacSensor : public text_sensor::TextSensor, public PollingComponent
        {
        public:
            FastconMacSensor() : PollingComponent(FASTCON_ENTITY_POLL_MS) {}
            void set_controller(FastconController *controller) { this->controller_ = controller; }
            /// Re-derive the state and publish it if it changed.
            void refresh();

        protected:
            void update() override { this->refresh(); }
            FastconController *controller_{nullptr};
            // Real text sensors gain a state only on their first publish; force
            // that once so an empty record reads as an empty state, not no state.
            bool published_{false};
        };

        /// The active shared mesh key as eight lowercase hex characters, or
        /// "unknown" while the key is not known.
        class FastconKeySensor : public text_sensor::TextSensor, public PollingComponent
        {
        public:
            FastconKeySensor() : PollingComponent(FASTCON_ENTITY_POLL_MS) {}
            void set_controller(FastconController *controller) { this->controller_ = controller; }
            void refresh();

        protected:
            void update() override { this->refresh(); }
            FastconController *controller_{nullptr};
            // See FastconMacSensor::published_ — force the first publish.
            bool published_{false};
        };

        /// Empties the discovery record (memory and preference) and re-enters
        /// discovery. A configured runtime-override key is kept and re-enumerated.
        class FastconClearPairingButton : public button::Button
        {
        public:
            void set_controller(FastconController *controller) { this->controller_ = controller; }

        protected:
            void press_action() override;
            FastconController *controller_{nullptr};
        };
    } // namespace fastcon
} // namespace esphome
#endif
