import json
import unittest

from route_inspection import RouteInspection


WALL = 1_789_594_460_000_000_000


def snow(stamp, *, species="wolf", plate="Б"):
    items = [
        {"name": "assembly", "value": {"object_indices": [1, 2, 3]}},
        {"name": "nameplate", "value": {"code": plate}},
        {"name": "aruco", "value": {"id": 0}},
        {"name": "gauge", "value": {"sector": "green"}},
        {"name": "animal", "value": None if species is None else {"species": species}},
        {"name": "aruco", "value": {"id": 9}},  # Another unbound marker outside the assembly.
    ]
    return {"state": "LIVE", "errors": [], "source_stamp_ns": str(stamp), "profile": "snow",
            "snow_objects": items, "detections": [{"name": "animal", "confidence": .68}]}


class RouteInspectionTests(unittest.TestCase):
    def setUp(self):
        self.inspector = RouteInspection()

    def frame(self, report, elapsed, captured=None):
        if captured is not None:
            report["source_stamp_ns"] = str(WALL + round(captured * 1e9))
        self.inspector.observe(json.dumps(report), 100 + elapsed, wall_ns=WALL + round(elapsed * 1e9))

    def test_snow_reader_dwell_preserves_target_and_index(self):
        self.inspector.begin("А2", 3, 100)
        self.frame(snow(WALL), .5, .2)
        self.frame(snow(WALL), .95, .65)
        self.assertEqual(self.inspector.snapshot(), [])
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(), [
            {"target": "А2", "index": 3, "plate": "Б", "marker": "0", "gauge": "зелёный", "animal": "волк"}
        ])
        self.inspector.finish()
        self.assertEqual(len(self.inspector.snapshot()), 1)

    def test_regional_readings_and_named_detection(self):
        self.inspector.begin("Г2", 7, 100)
        report = {"state": "LIVE", "regions": {"readings": [
            {"name": "nameplate", "value": {"code": "АБ"}},
            {"name": "gauge", "reason": "boundary",
             "diagnostics": {"candidates": [{"boundary_arrow_verified": True}]}},
        ]}, "detections": [{"name": "deer"}]}
        self.frame(report, .4, .2)
        self.frame(report, .8, .6)
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(), [
            {"target": "Г2", "index": 7, "plate": "АБ", "gauge": "между красным и зелёным", "animal": "олень"}
        ])

    def test_pre_dwell_future_stale_and_duplicate_frames_are_not_votes(self):
        self.frame(snow(WALL), 0, -.2)
        self.inspector.begin("Г4", 9, 100.3)
        self.frame(snow(WALL), .35, .29)
        self.frame(snow(WALL), .6, .61)
        self.frame(snow(WALL), 1.4, .45)
        self.frame(snow(WALL), 1.5, 1.2)
        self.frame(snow(WALL), 1.7, 1.2)
        self.inspector.finish()
        self.frame(snow(WALL), 1.9, 1.8)
        self.assertEqual(self.inspector.snapshot(), [{"target": "Г4", "index": 9}])

    def test_readings_never_survive_disagreement_or_another_run(self):
        self.inspector.begin("А4", 2, 100)
        self.frame(snow(WALL, species=None, plate="А"), .4, .2)
        self.frame(snow(WALL, species=None, plate="Б"), .8, .6)
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(),
                         [{"target": "А4", "index": 2, "marker": "0", "gauge": "зелёный"}])
        self.inspector.snapshot()[0]["target"] = "changed"
        self.assertEqual(self.inspector.snapshot()[0]["target"], "А4")
        self.inspector.start_run()
        self.assertEqual(self.inspector.snapshot(), [])

    def test_no_mixing_two_assemblies(self):
        self.inspector.begin("А2", 0, 100)
        report = snow(WALL, species=None)
        report["snow_objects"].append({"name": "assembly", "value": {"object_indices": [5]}})
        self.frame(report, .4, .2)
        self.frame(report, .8, .6)
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(), [{"target": "А2", "index": 0}])

    def test_stable_reread_keeps_votes_and_rejects_frames_captured_during_the_move(self):
        self.inspector.begin("А2", 1, 100)
        front = {"state":"LIVE","regions":{"readings":[{"name":"nameplate","value":{"code":"Б"}}]}}
        self.frame(front, .4, .2)
        self.frame(front, .85, .6)
        self.inspector.begin("А2", 1, 101.5)
        for received, captured in ((1.60, 1.24), (1.70, 1.35)):
            self.frame(snow(WALL,plate="Г",species=None), received, captured)
        side = {"state":"LIVE","regions":{"readings":[{"name":"gauge","value":{"sector":"green"}}]},
                "detections":[{"name":"wolf"}]}
        self.frame(side, 1.9, 1.7)
        self.frame(side, 2.4, 2.2)
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(), [
            {"target":"А2","index":1,"plate":"Б","gauge":"зелёный","animal":"волк"}
        ])

    def test_returning_to_the_same_stop_keeps_one_result(self):
        self.inspector.begin("А2", 1, 100)
        self.frame(snow(WALL), .5, .2)
        self.frame(snow(WALL), .95, .65)
        self.inspector.finish()
        self.inspector.begin("А2", 1, 102)
        self.inspector.finish()
        self.assertEqual(self.inspector.snapshot(), [
            {"target": "А2", "index": 1, "plate": "Б", "marker": "0", "gauge": "зелёный", "animal": "волк"}
        ])


if __name__ == "__main__":
    unittest.main()
