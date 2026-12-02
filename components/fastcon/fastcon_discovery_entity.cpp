#include <cstdio>
#include <string>

#include "fastcon_controller.h"
#include "fastcon_discovery_entity.h"

#ifdef USE_FASTCON_DISCOVERY
namespace esphome
{
    namespace fastcon
    {
        static std::string mac_line(const DiscoveredBulb &bulb)
        {
            char line[80];
            const auto &did = bulb.did;
            bool known = false;
            for (uint8_t byte : did)
                known |= byte != 0;
            if (known)
                snprintf(line, sizeof(line), "%u: %02x:%02x:%02x:%02x:%02x:%02x (%s)", (unsigned) bulb.light_id,
                         did[5], did[4], did[3], did[2], did[1], did[0], bulb.claimed != 0 ? "claimed" : "pending");
            else
                snprintf(line, sizeof(line), "%u: identity unknown (%s)", (unsigned) bulb.light_id,
                         bulb.claimed != 0 ? "claimed" : "pending");
            return line;
        }

        void FastconMacSensor::refresh()
        {
            if (this->controller_ == nullptr)
                return;
            const DiscoveryRecord &record = this->controller_->discovery_record();
            std::string state;
            for (uint8_t i = 0; i < record.count; i++)
            {
                if (i != 0)
                    state += '\n';
                state += mac_line(record.bulbs[i]);
            }
            if (state != this->state || !this->published_)
            {
                this->published_ = true;
                this->publish_state(state);
            }
        }

        void FastconKeySensor::refresh()
        {
            if (this->controller_ == nullptr)
                return;
            const DiscoveryRecord &record = this->controller_->discovery_record();
            std::string state;
            if (record.key_known != 0)
            {
                char hex[9];
                snprintf(hex, sizeof(hex), "%02x%02x%02x%02x", record.key[0], record.key[1], record.key[2],
                         record.key[3]);
                state = hex;
            }
            else
                state = "unknown";
            if (state != this->state || !this->published_)
            {
                this->published_ = true;
                this->publish_state(state);
            }
        }

        void FastconClearPairingButton::press_action()
        {
            if (this->controller_ != nullptr)
                this->controller_->clear_pairing();
        }
    } // namespace fastcon
} // namespace esphome
#endif
