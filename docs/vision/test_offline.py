"""Engineering checks on PDF mockups and controlled variations, not field validation."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from offline import (associate, cv2, gauges, inspect, judge_text, markers, np,
                     plate_rois, read_image)

ROOT = Path(__file__).parent
FIXTURES = ROOT / 'fixtures'
TESSERACT = shutil.which('tesseract') or r'C:\Program Files\Tesseract-OCR\tesseract.exe'


class VisionTests(unittest.TestCase):
    def image(self, name):
        return read_image(FIXTURES / f'{name}.png')

    def test_pdf_dictionary_ambiguity_is_preserved(self):
        found = markers(self.image('pdf-marker'))
        keys = {(m['dictionary'], m['id']) for m in found}
        self.assertIn(('DICT_6X6_50', 1), keys)
        self.assertIn(('DICT_6X6_100', 1), keys)
        self.assertGreater(len({m['dictionary'] for m in found}), 1)
        self.assertTrue(all(m['number'] is None for m in found))

    def test_marker_new_ids_and_rotations(self):
        for ident in (0, 7, 23, 49):
            code = cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_50), ident, 160)
            canvas = cv2.copyMakeBorder(code, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=255)
            for turns in range(4):
                with self.subTest(ident=ident, quarter_turns=turns):
                    result = markers(np.rot90(canvas, turns).copy(), 'DICT_6X6_50')
                    self.assertEqual([m['id'] for m in result], [ident])

    def test_invalid_dictionary(self):
        with self.assertRaises(ValueError):
            markers(self.image('pdf-marker'), 'DICT_MISSING')

    def test_pdf_original_gauge(self):
        result = gauges(self.image('pdf-gauge'))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['sector'], 'green')

    def test_gauge_variations_and_full_rotations(self):
        for color in ('red', 'green'):
            for turns in range(4):
                with self.subTest(color=color, quarter_turns=turns):
                    result = gauges(np.rot90(self.image(f'gauge-{color}'), turns).copy())
                    self.assertEqual(len(result), 1)
                    self.assertEqual(result[0]['sector'], color)

    def test_gauge_rejects_boundary_outside_missing_pointer(self):
        for name, reason in [('gauge-boundary', 'boundary'), ('gauge-outside', 'outside_sectors'),
                             ('pdf-dial-empty', 'pointer_ambiguous')]:
            with self.subTest(name=name):
                result = gauges(self.image(name))
                self.assertEqual(len(result), 1)
                self.assertIsNone(result[0]['sector'])
                self.assertEqual(result[0]['reason'], reason)

    def test_bidirectional_line_is_not_a_pointer(self):
        image = self.image('pdf-dial-empty')
        g = gauges(image)[0]
        cx, cy = (round(v) for v in g['center'])
        reach = round(g['radius_px'] * .8)
        cv2.line(image, (cx-reach, cy), (cx+reach, cy), (0, 0, 0), 10)
        self.assertIsNone(gauges(image)[0]['sector'])

    def test_marker_pair_follows_swapped_ids(self):
        for scene, ids in [('scene', [7, 23]), ('scene-swapped', [23, 7])]:
            with self.subTest(scene=scene):
                result = inspect(self.image(scene), 'DICT_6X6_50')
                self.assertEqual([g['sector'] for g in result['gauges']], ['green', 'red'])
                self.assertEqual([g['association']['id'] for g in result['gauges']], ids)
                self.assertTrue(all(g['state'] == 'UNKNOWN' for g in result['gauges']))

    def test_unknown_dictionary_does_not_pair(self):
        result = inspect(self.image('scene'))
        self.assertEqual(len(result['gauges']), 2)
        self.assertTrue(all(g['association'] is None for g in result['gauges']))
        self.assertIn('unknown_dictionary', result['warnings'])

    def test_equal_distance_markers_do_not_pair(self):
        g = [{'center': [200, 200], 'radius_px': 50, 'association': None}]
        candidates = [{'center': [300, 200], 'side_px': 100, 'id': 3, 'dictionary': 'DICT_6X6_50'},
                      {'center': [100, 200], 'side_px': 100, 'id': 4, 'dictionary': 'DICT_6X6_50'}]
        associate(g, candidates)
        self.assertIsNone(g[0]['association'])

    def test_marker_is_not_shared_by_two_gauges(self):
        dials = [{'center': [100, y], 'radius_px': 50, 'association': None} for y in (100, 300)]
        candidates = [{'center': [200, 200], 'side_px': 100, 'id': 3, 'dictionary': 'DICT_6X6_50'}]
        associate(dials, candidates)
        self.assertTrue(all(g['association'] is None for g in dials))

    def test_empty_scene_and_red_distractor(self):
        image = np.full((400, 400, 3), 255, np.uint8)
        cv2.circle(image, (200, 200), 80, (0, 0, 255), -1)
        result = inspect(image)
        self.assertEqual(result['gauges'], [])
        self.assertEqual(result['markers'], [])
        self.assertEqual(result['plates'], [])

    def test_broken_image(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / 'bad.png'
            path.write_bytes(b'not an image')
            with self.assertRaises(ValueError):
                read_image(path)

    def test_missing_ocr_is_explicit(self):
        result = inspect(self.image('pdf-plate'))
        self.assertEqual(result['plates'][0]['reason'], 'ocr_unavailable')
        self.assertEqual(result['plates'][0]['code'], '')
        failed = inspect(self.image('pdf-plate'), tesseract='nonexistent-rtk-tesseract.exe')
        self.assertEqual(failed['plates'][0]['reason'], 'ocr_error')

    @unittest.skipUnless(Path(TESSERACT).is_file(), 'Local Tesseract required')
    def test_pdf_ocr_scripts_remain_distinct(self):
        plate = inspect(self.image('pdf-plate'), tesseract=TESSERACT)['plates'][0]
        texts = {a['language']: a['normalized'] for a in plate['alternatives']}
        self.assertEqual(texts['eng'], 'A')
        self.assertEqual(texts['rus'], '\u0410')
        self.assertIsNone(plate['candidate_code'])
        self.assertFalse(plate['valid'])

    @unittest.skipUnless(Path(TESSERACT).is_file(), 'Local Tesseract required')
    def test_ocr_changed_text_and_blank(self):
        for text, expected in [('K7', 'K7'), ('B3', None), ('', None)]:
            with self.subTest(text=text):
                image = self.image(f'plate-{text or "empty"}')
                plate = inspect(image, language='eng', tesseract=TESSERACT)['plates'][0]
                self.assertEqual(plate['candidate_code'], expected)
                if text == 'B3':
                    self.assertTrue(plate['alternatives'][0]['raw'])
                    self.assertLess(plate['alternatives'][0]['score'], 80)
                self.assertFalse(plate['valid'])

    def test_json_and_human_log_do_not_invent_time_or_confirmation(self):
        result = inspect(self.image('scene'), 'DICT_6X6_50')
        result['frame_id'] = 'test-frame'
        result['observed_at'] = None
        self.assertEqual(json.loads(json.dumps(result)), result)
        text = judge_text(result, 'scene.png')
        self.assertIn('Время кадра: НЕИЗВЕСТНО', text)
        self.assertIn('итог UNKNOWN', text)
        self.assertIn('подтверждения нет', text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
