import unittest
from unittest.mock import Mock
import cv2
import numpy as np
from yolo_obb import Detector, letterbox, detections, annotate, filter_object_size, MAX_OBJECT_SPAN_FRACTIONS


class ObbTests(unittest.TestCase):
    def test_animal_refinement_maps_crop_and_deduplicates_one_species(self):
        def box(name,confidence,xy):
            a,b,c,d=xy
            return dict(name=name,confidence=confidence,corners=np.float32([[a,b],[c,b],[c,d],[a,d]]))
        detector=Detector.__new__(Detector)
        detector.refine_animals=True
        detector.task='detect';detector.names=dict(enumerate(['gauge','nameplate','aruco','deer','bear']))
        plate=box('nameplate',.9,(200,100,250,150))
        bear=box('deer',.4,(199,183,232,247))
        deer=box('deer',.8,(64,50,94,110))
        original=deer['corners'].copy()
        detector._predict=Mock(side_effect=[[plate,bear],[deer]])
        # Keep zoom/dedup fixtures below the cap; threshold boundaries have a separate test.
        image=np.zeros((600,800,3),np.uint8)
        result=detector.predict(image)
        self.assertEqual([r['name'] for r in result],['nameplate','deer'])
        np.testing.assert_array_equal(result[1]['corners'],original+[136,135])
        np.testing.assert_array_equal(deer['corners'],original)
        self.assertEqual(detector._predict.call_args_list[1].args[0].shape,(160,160,3))
        self.assertEqual(detector._predict.call_args_list[0].kwargs,dict(confidence=.05))

    def test_conflicting_species_abstain_instead_of_comparing_scale_scores(self):
        detector=Detector.__new__(Detector);detector.task='detect';detector.refine_animals=True
        detector.names=dict(enumerate(['gauge','nameplate','aruco','deer','bear']))
        def box(name,score,xy):
            a,b,c,d=xy
            return dict(name=name,confidence=score,corners=np.float32([[a,b],[c,b],[c,d],[a,d]]))
        plate=box('nameplate',.9,(200,100,250,150))
        deer=box('deer',.95,(64,50,94,110))
        for score in (.1,.4):
            bear=box('bear',score,(199,183,232,247))
            detector._predict=Mock(side_effect=[[plate,bear],[deer]])
            with self.subTest(full_frame_score=score):
                self.assertEqual(detector.predict(np.zeros((600,800,3),np.uint8)),[plate])

    def test_no_plate_or_legacy_model_does_not_trigger_extra_inference(self):
        detector=Detector.__new__(Detector);detector.task='detect';detector.refine_animals=True
        detector.names=dict(enumerate(['gauge','nameplate','aruco','deer','bear']))
        detector._predict=Mock(return_value=[])
        self.assertEqual(detector.predict(np.zeros((300,400,3),np.uint8)),[])
        detector._predict.assert_called_once()
        detector.task='obb';detector._predict.reset_mock()
        self.assertEqual(detector.predict(np.zeros((300,400,3),np.uint8)),[])
        detector._predict.assert_called_once()

    def test_low_score_proposals_are_not_published_and_people_above_cell_are_excluded(self):
        detector=Detector.__new__(Detector);detector.task='detect';detector.refine_animals=True
        detector.names=dict(enumerate(['gauge','nameplate','aruco','deer','bear']))
        def box(name,score,xy):
            a,b,c,d=xy
            return dict(name=name,confidence=score,corners=np.float32([[a,b],[c,b],[c,d],[a,d]]))
        plate=box('nameplate',.9,(200,100,250,150))
        low=box('deer',.1,(200,185,232,247))
        person=box('deer',.8,(200,0,300,80))
        detector._predict=Mock(side_effect=[[plate,low,person],[]])
        self.assertEqual(detector.predict(np.zeros((600,800,3),np.uint8)),[plate])

    def test_live_default_keeps_single_pass_without_floor_filter(self):
        detector=Detector.__new__(Detector);detector.refine_animals=False
        item=dict(name='aruco',confidence=.9,corners=np.float32([[10,10],[30,10],[30,30],[10,30]]))
        detector._predict=Mock(return_value=[item])
        self.assertEqual(detector.predict(np.zeros((300,400,3),np.uint8)),[item])
        detector._predict.assert_called_once()

    def test_size_limit_covers_all_classes_and_scales_with_frame(self):
        self.assertEqual(MAX_OBJECT_SPAN_FRACTIONS,dict(gauge=.15,nameplate=.15,aruco=118/720,deer=.225,bear=.225))
        for name, fraction in MAX_OBJECT_SPAN_FRACTIONS.items():
            for scale in (1,2):
                limit = 500*fraction*scale
                def box(span):
                    return dict(name=name, confidence=.99, corners=np.float32([[0,0],[span,0],[span,span],[0,span]]))
                allowed, oversized = box(limit), box(limit+1)
                before = oversized['corners'].copy()
                rejected = []
                with self.subTest(name=name,scale=scale):
                    self.assertEqual(filter_object_size([allowed,oversized],(500*scale,900*scale,3),rejected),[allowed])
                    self.assertEqual(rejected[0]['reason'],'object_too_large')
                    self.assertEqual(rejected[0]['limit_px'],limit)
                    np.testing.assert_array_equal(oversized['corners'],before)

    def test_field_marker_and_tall_deer_limits_are_inclusive(self):
        for name,width,height,accepted in [('aruco',118,118,True),('aruco',119,118,False),
                ('deer',162,243,True),('deer',163,243,False),('deer',162,244,False),
                ('bear',162,243,False)]:
            item=dict(name=name,confidence=.99,corners=np.float32([[0,0],[width,0],[width,height],[0,height]]))
            with self.subTest(name=name,width=width,height=height):
                self.assertEqual(bool(filter_object_size([item],(720,1280,3))),accepted)

    def test_size_is_measured_before_clipping_and_for_rotated_boxes(self):
        for corners in (np.float32([[-500,-500],[20,-500],[20,20],[-500,20]]),
                        cv2.boxPoints(((250,250),(100,100),45))):
            with self.subTest(corners=corners.tolist()):
                item=dict(name='aruco',confidence=.99,corners=corners)
                self.assertEqual(filter_object_size([item],(500,900,3)),[])

    def test_oversized_animal_does_not_trigger_zoom_or_get_readmitted(self):
        detector=Detector.__new__(Detector);detector.refine_animals=True;detector.task='detect'
        detector.names=dict(enumerate(['gauge','nameplate','aruco','deer','bear']))
        large=dict(name='deer',confidence=.9,corners=np.float32([[100,100],[300,100],[300,290],[100,290]]))
        detector._predict=Mock(return_value=[large])
        rejected=[]
        self.assertEqual(detector.predict(np.zeros((300,400,3),np.uint8),rejected=rejected),[])
        self.assertEqual(len(rejected),1)
        detector._predict.assert_called_once()

    def test_default_detector_filters_before_return_and_overlay_marks_skip(self):
        detector=Detector.__new__(Detector);detector.refine_animals=False
        large=dict(name='aruco',confidence=.99,corners=np.float32([[50,50],[300,50],[300,150],[50,150]]))
        detector._predict=Mock(return_value=[large]);image=np.zeros((300,400,3),np.uint8);rejected=[]
        self.assertEqual(detector.predict(image,rejected=rejected),[])
        canvas=annotate(image,[],2,rejected=rejected)
        self.assertTrue(np.any(np.all(canvas==(40,40,240),axis=2)))
        np.testing.assert_array_equal(image,0)

    def test_aruco_threshold_only(self):
        rows = np.array([[50, 50, 20, 20, .749, .1],
                         [100, 100, 20, 20, .75, .1],
                         [150, 150, 20, 20, .9, .1],
                         [200, 200, 20, 20, .1, .36]], np.float32)
        for task in ('detect', 'obb'):
            output = rows if task == 'detect' else np.column_stack((rows, np.zeros(len(rows))))
            found = detections(output.T[None], {0: 'aruco', 1: 'deer'}, 1, 0, 0, task=task)
            self.assertEqual([x['name'] for x in found], ['aruco', 'aruco', 'deer'])
            self.assertAlmostEqual(found[1]['confidence'], .75)

    def test_detect_inverse_and_class_aware_nms(self):
        rows = np.array([[160, 160, 100, 50, .9, .1],
                         [160, 160, 100, 50, .8, .1],
                         [160, 160, 100, 50, .1, .85]], np.float32).T[None]
        found = detections(rows, {0: 'deer', 1: 'bear'}, .25, 0, 70, task='detect')
        self.assertEqual([x['name'] for x in found], ['deer', 'bear'])
        np.testing.assert_allclose(found[0]['corners'].mean(axis=0), [640, 360])
        np.testing.assert_allclose(np.ptp(found[0]['corners'], axis=0), [400, 200])
        self.assertEqual(detections(np.zeros((1, 6, 5)), {0: 'a', 1: 'b'}, 1, 0, 0, task='detect'), [])
        for invalid in (rows[:, :-1], np.full(rows.shape, np.nan)):
            with self.assertRaises(ValueError):
                detections(invalid, {0: 'a', 1: 'b'}, 1, 0, 0, task='detect')

    def test_letterbox_and_inverse(self):
        image = np.zeros((720, 1280, 3), np.uint8)
        tensor, scale, left, top = letterbox(image, 640)
        self.assertEqual(tensor.shape, (1, 3, 640, 640))
        self.assertEqual((scale, left, top), (.5, 0, 140))
        rows = np.array([[[320], [320], [100], [50], [.9], [0]]], np.float32)
        found = detections(rows, {0: 'gauge'}, scale, left, top)
        np.testing.assert_allclose(found[0]['corners'].mean(axis=0), [640, 360])
        self.assertEqual(annotate(image, found, 50).shape, image.shape)
        rows[0, -1, 0] = np.pi / 2
        rotated = detections(rows, {0: 'gauge'}, scale, left, top)[0]['corners']
        np.testing.assert_allclose(np.ptp(rotated, axis=0), [100, 200], atol=.001)

    def test_nms_is_class_aware(self):
        # Same class duplicate suppressed; overlapping different class retained.
        rows = np.array([[100, 100, 40, 20, .9, .1, .2],
                         [100, 100, 40, 20, .8, .1, .2],
                         [100, 100, 40, 20, .1, .9, .2]], np.float32).T[None]
        result = detections(rows, {0: 'a', 1: 'b'}, 1, 0, 0)
        self.assertEqual({r['class_id'] for r in result}, {0, 1})
        self.assertEqual(len(result), 2)

    def test_empty_and_invalid(self):
        self.assertEqual(detections(np.zeros((1, 6, 5)), {0: 'a'}, 1, 0, 0), [])
        with self.assertRaises(ValueError):
            detections(np.zeros((1, 5, 5)), {0: 'a'}, 1, 0, 0)
        with self.assertRaises(ValueError):
            detections(np.full((1, 6, 5), np.nan), {0: 'a'}, 1, 0, 0)


if __name__ == '__main__':
    unittest.main()
