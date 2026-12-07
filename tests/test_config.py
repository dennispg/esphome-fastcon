"""Exercise explicit-key configuration through ESPHome's validation pipeline."""

import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
BASE = yaml.safe_load((ROOT / "tests/test-arduino.yaml").read_text())
BASE["external_components"][0]["source"]["path"] = str(ROOT / "components")


class ConfigTest(unittest.TestCase):
    def validate(self, config, valid, message=""):
        with tempfile.TemporaryDirectory(prefix="fastcon-config-") as directory:
            path = Path(directory) / "test.yaml"
            path.write_text(yaml.safe_dump(config))
            result = subprocess.run(
                [os.environ.get("ESPHOME", "esphome"), "config", str(path)],
                text=True, capture_output=True, check=False,
            )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, valid, output)
        if message:
            self.assertIn(message, output)

    def test_defaults(self):
        config = copy.deepcopy(BASE)
        del config["fastcon"]["tx_power"]
        self.validate(config, True)

    def test_all_existing_options(self):
        config = copy.deepcopy(BASE)
        config["fastcon"].update({
            "adv_interval_min": 32, "adv_interval_max": 64,
            "adv_duration": 100, "adv_gap": 20, "max_queue_size": 2,
            "repeat_count": 5, "tx_power": 9,
        })
        self.validate(config, True)

    def test_minimum_queue_size_required_for_group_scenes(self):
        config = copy.deepcopy(BASE)
        config["fastcon"]["max_queue_size"] = 1
        self.validate(config, False, "max_queue_size must be at least 2")
        config["fastcon"]["max_queue_size"] = 2
        self.validate(config, True)

    def test_explicit_mesh_key_requires_eight_hex_digits(self):
        for key in ("-0000001", "0x123456", "1234_567", "1234567g", "1234567", "123456789"):
            with self.subTest(key=key):
                config = copy.deepcopy(BASE)
                config["fastcon"]["mesh_key"] = key
                self.validate(config, False, "8 hex digits")

        for key in ("31323334", "31 32 33 34", "aAbBcCdD"):
            with self.subTest(key=key):
                config = copy.deepcopy(BASE)
                config["fastcon"]["mesh_key"] = key
                self.validate(config, True)

    @staticmethod
    def bridge_config(lights=False, mesh_key=None, api=None):
        """BASE as a radio bridge: on the network, with the API unless api is False."""
        config = copy.deepcopy(BASE)
        config["wifi"] = {"ssid": "test-network", "password": "test-password"}
        if api is not False:
            config["api"] = {"custom_services": True} if api is None else api
        config["fastcon"] = {"bridge": True}
        if mesh_key:
            config["fastcon"]["mesh_key"] = mesh_key
        if not lights:
            del config["light"]
            del config["button"]
        return config

    def test_bridge_alone_needs_no_mesh_key(self):
        self.validate(self.bridge_config(), True)

    def test_bridge_with_lights_and_a_mesh_key(self):
        self.validate(self.bridge_config(lights=True, mesh_key="12345678"), True)

    def test_mesh_key_required_without_bridge(self):
        config = copy.deepcopy(BASE)
        del config["fastcon"]["mesh_key"]
        self.validate(config, False, "mesh_key is required")

    def test_lights_on_a_bridge_need_a_mesh_key(self):
        self.validate(self.bridge_config(lights=True), False, "needs a mesh_key")

    def test_group_actions_on_a_bridge_need_a_mesh_key(self):
        actions = {
            "fastcon.set_group": {"light_id": 2, "group_id": 1},
            "fastcon.assign_members": {},
        }
        for name, action in actions.items():
            with self.subTest(action=name):
                button = {
                    "platform": "template", "name": "Group", "on_press": [{name: action}],
                }
                config = self.bridge_config()
                config["button"] = [button]
                self.validate(config, False, f"{name} needs a mesh_key")
                config = self.bridge_config(mesh_key="12345678")
                config["button"] = [button]
                self.validate(config, True)

    def test_bridge_needs_api_custom_services(self):
        self.validate(self.bridge_config(api={}), False, "custom_services: true")
        self.validate(self.bridge_config(api=False), False, "custom_services: true")


if __name__ == "__main__":
    unittest.main()
