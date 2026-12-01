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


if __name__ == "__main__":
    unittest.main()
