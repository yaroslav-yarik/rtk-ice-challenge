import json
from pathlib import Path
import unittest

from layouts import LAYOUTS, make_layout


_ROOT = Path(__file__).resolve().parents[3]
_ARCHIVE_LAYOUT = (
    _ROOT / "recordings/2026-10-31/pi/var/www/rtk-lichtblick/rtk-field-navigation-layout-v6.json"
)


def _panel_ids(node):
    if isinstance(node, str):
        return [node]
    assert node["direction"] in {"row", "column"}
    assert 0 < node["splitPercentage"] < 100
    return _panel_ids(node["first"]) + _panel_ids(node["second"])


class CompetitionLayoutsTests(unittest.TestCase):
    def setUp(self):
        self.original = json.loads(_ARCHIVE_LAYOUT.read_bytes())

    def test_role_files_and_active_panels_are_distinct(self):
        self.assertEqual(LAYOUTS, {"city": "rtk-city-v1.json", "snow": "rtk-snow-v1.json"})
        city = make_layout(self.original, "city")
        snow = make_layout(self.original, "snow")
        expected = {
            "city": ["Image!camera", "3D!c1", "Teleop!chassis", "Teleop!sensors"],
            "snow": ["Image!camera", "Teleop!field", "Teleop!chassis", "Teleop!inspection"],
        }
        for role, result in (("city", city), ("snow", snow)):
            with self.subTest(role=role):
                ids = _panel_ids(result["layout"])
                self.assertEqual(ids, expected[role])
                self.assertEqual(set(result["configById"]), set(ids))
                self.assertTrue(all(panel["lichtblickPanelTitle"] for panel in result["configById"].values()))
                self.assertNotIn("CallService!", json.dumps(result))
                layout = result["layout"]
                self.assertEqual(layout["direction"], "row")
                self.assertEqual(layout["first"]["direction"], "column")
                self.assertEqual(layout["second"]["direction"], "column")
                self.assertEqual(layout["first"]["splitPercentage"], layout["second"]["splitPercentage"])
                self.assertEqual(layout["first"]["first"], "Image!camera")
                self.assertEqual(layout["second"]["first"], city["layout"]["second"]["first"])
        self.assertEqual(city["configById"]["Teleop!sensors"]["rtkTaskRole"], "city")
        self.assertEqual(city["configById"]["Teleop!sensors"]["lichtblickPanelTitle"], "Дорожные знаки")
        self.assertEqual(city["userNodes"], {})

    def test_scan_and_camera_do_not_carry_the_previous_field(self):
        for role in LAYOUTS:
            with self.subTest(role=role):
                config = make_layout(self.original, role)["configById"]
                self.assertEqual(config["Image!camera"]["lichtblickPanelTitle"], "Камера")
                self.assertEqual(config["Image!camera"]["imageMode"]["imageTopic"], "/s1/camera/video")
                if role == "city":
                    self.assertEqual(config["3D!c1"]["lichtblickPanelTitle"], "Скан лидара C1")
                    self.assertEqual(config["3D!c1"]["followTf"], "laser")
                    self.assertEqual(set(config["3D!c1"]["topics"]), {"/scan"})
                    self.assertTrue(config["3D!c1"]["topics"]["/scan"]["visible"])
                else:
                    self.assertEqual(config["Teleop!field"]["rtkTaskRole"], "snow-field")
                self.assertNotIn("/navigation/", json.dumps(config))
                for panel in {"3D!c1", "Image!camera"}.intersection(config):
                    self.assertTrue(all(
                        value == "/disabled"
                        for field, value in config[panel]["publish"].items()
                        if field.endswith("Topic")
                    ))
                teleop = config["Teleop!chassis"]
                self.assertEqual(teleop["lichtblickPanelTitle"], "Ручное управление")
                self.assertEqual(teleop["topic"], "/teleop/cmd_vel")
                self.assertEqual(teleop["rtkMaxSpeed"], self.original["configById"]["Teleop!chassis"]["rtkMaxSpeed"])

    def test_snow_inspection_uses_task_panel_without_chassis_configuration(self):
        snow = make_layout(self.original, "snow")
        self.assertEqual(snow["configById"]["Teleop!inspection"], {
            "rtkTaskRole": "snow",
            "lichtblickPanelTitle": "Манометры и животные",
        })
        self.assertEqual(snow["userNodes"], {})
        self.assertNotIn("RawMessages!", json.dumps(snow))

    def test_preserves_original_and_rejects_unknown_role(self):
        layout = make_layout(self.original, "city")
        layout["configById"]["Image!camera"]["imageMode"]["imageTopic"] = "/changed"
        layout["configById"]["3D!c1"]["topics"]["/scan"]["visible"] = False
        self.assertEqual(self.original, json.loads(_ARCHIVE_LAYOUT.read_bytes()))
        with self.assertRaises(ValueError):
            make_layout(self.original, "archive")


if __name__ == "__main__":
    unittest.main()
