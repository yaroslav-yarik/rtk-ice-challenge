from pathlib import Path
import copy
import hashlib
import subprocess
import sys
import unittest
from unittest.mock import patch

from offline import cv2, np, gauges, camera_pointer, plate_rois
from region_readers import (build_letter_model, canonical, glyph_holes, read_detections,
                            read_marker, read_plate, validate_letter_model)
from series import Confirmation


def plate(letter):
    im = np.full((180,180,3),190,np.uint8)
    cv2.rectangle(im,(12,12),(168,168),(70,30,140),6)
    cv2.putText(im,letter,(35,138),cv2.FONT_HERSHEY_SIMPLEX,3.5,(15,15,15),8,cv2.LINE_AA)
    return im


def dial(sector=None):
    im = np.full((250,220,3),180,np.uint8)
    center=(110,130);radius=75
    cv2.ellipse(im,center,(radius,radius),0,180,270,(65,110,10),-1)
    cv2.ellipse(im,center,(radius,radius),0,270,360,(75,30,130),-1)
    cv2.line(im,center,(110,55),(15,15,15),3)
    for color in (['red','green'] if sector=='both' else [sector]):
        if color:
            angle=np.deg2rad(-35 if color=='red' else -145)
            end=(round(110+60*np.cos(angle)),round(130+60*np.sin(angle)))
            cv2.arrowedLine(im,center,end,(15,15,15),5,tipLength=.18)
    return im


class RegionReaderTests(unittest.TestCase):
    def test_camera_pointer_ignores_printed_divider(self):
        for sector in ('red','green'):
            with self.subTest(sector=sector):
                result=gauges(dial(sector),camera=True)
                self.assertEqual(len(result),1)
                self.assertEqual(result[0]['sector'],sector)
                self.assertEqual(result[0]['state'],'UNKNOWN')

    def test_narrow_projected_dial_uses_the_actual_pointer_pivot(self):
        for sector in ('red', 'green'):
            image = cv2.resize(dial(sector), (132, 250), interpolation=cv2.INTER_CUBIC)
            with self.subTest(sector=sector):
                self.assertEqual(gauges(image, camera=True)[0]['sector'], sector)

    def test_dark_green_tinted_pointer_is_not_removed_as_sector_ink(self):
        image = dial('green')
        needle = np.all(image == (15,15,15), axis=2)
        image[needle] = (48,54,20)
        result = gauges(image, camera=True)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['sector'], 'green')

    def test_dark_green_fill_is_not_mistaken_for_the_needle(self):
        image = dial('red')
        image[np.all(image == (65,110,10), axis=2)] = (36,60,6)
        self.assertEqual(gauges(image,camera=True)[0]['sector'],'red')

    def test_cyan_tinted_paper_does_not_enlarge_the_scale(self):
        image = dial('red')
        paper = cv2.cvtColor(np.uint8([[[95,70,180]]]),cv2.COLOR_HSV2BGR)[0,0]
        image[np.all(image == 180,axis=2)] = paper
        self.assertEqual(gauges(image,camera=True)[0]['sector'],'red')

    def test_boundary_arrow_is_distinct_from_a_printed_divider(self):
        image = dial()
        cv2.arrowedLine(image,(110,130),(110,70),(15,15,15),7,tipLength=.3)
        result = gauges(image,camera=True)
        self.assertEqual(len(result),1)
        self.assertIsNone(result[0]['sector'])
        self.assertEqual(result[0]['reason'],'boundary')
        self.assertTrue(result[0]['boundary_arrow_verified'])
        for width in (3,5,9):
            empty=dial();cv2.line(empty,(110,130),(110,55),(15,15,15),width)
            with self.subTest(divider_width=width):
                self.assertTrue(all(g['sector'] is None and g['reason']!='boundary' for g in gauges(empty,camera=True)))

    def test_boundary_and_second_pointer_are_ambiguous(self):
        image=dial('red')
        cv2.arrowedLine(image,(110,130),(110,70),(15,15,15),7,tipLength=.3)
        self.assertTrue(all(g['sector'] is None and g['reason']!='boundary' for g in gauges(image,camera=True)))

    def test_boundary_arrow_can_taper_near_the_outer_edge(self):
        image = dial()
        cv2.arrowedLine(image, (110,130), (110,61), (15,15,15), 7, tipLength=.3)
        result = gauges(image, camera=True)
        self.assertEqual(result[0]['reason'], 'boundary')
        self.assertIsNone(result[0]['sector'])

    def test_conflicting_pivot_readings_do_not_choose_a_color(self):
        def pointer(dark, red, green, cx, cy, radius, **kwargs):
            angle = next(angles)
            return [] if angle is None else [(np.deg2rad(angle), .8*radius, 20, False)]
        angles = iter([-145, -35, None])
        with patch('offline.camera_pointer', side_effect=pointer):
            result = gauges(dial('both'), camera=True)
        self.assertIsNone(result[0]['sector'])
        self.assertEqual(result[0]['reason'], 'geometry_conflict')

    def test_upright_camera_profile_rejects_direction_below_pivot(self):
        dark = np.zeros((220,220), np.uint8)
        cv2.line(dark, (110,110), (150,170), 1, 5)
        green = np.ones(dark.shape, bool)
        self.assertEqual(camera_pointer(dark.astype(bool), ~green, green, 110,110,80), [])

    def test_missing_or_conflicting_pointer_abstains(self):
        for sector in (None,'both'):
            with self.subTest(sector=sector):
                self.assertTrue(all(g['sector'] is None for g in gauges(dial(sector),camera=True)))

    def test_camera_profile_rejects_upside_down_or_sideways_cards(self):
        for turns in (1,2,3):
            with self.subTest(turns=turns):
                result=gauges(np.rot90(dial('red'),turns).copy(),camera=True)
                self.assertTrue(all(g['sector'] is None for g in result))

    def test_unreliable_color_cast_abstains_without_changing_input(self):
        image=np.clip(dial('red').astype(float)*[.7,.5,.4],0,255).astype(np.uint8)
        before=image.copy()
        self.assertTrue(all(g['sector'] is None for g in gauges(image,camera=True)))
        np.testing.assert_array_equal(image,before)

    def test_letter_templates_generalize_and_reject_unknown(self):
        model=build_letter_model([('А',plate('A')),('В',plate('B'))],'rus')
        for code,drawn in [('А','A'),('В','B')]:
            image=cv2.convertScaleAbs(plate(drawn),alpha=.8,beta=10)
            value,reason,details=read_plate(image,letter_model=model)
            self.assertEqual(value,dict(code=code,language='rus'))
            self.assertEqual(reason,'single_frame')
        self.assertIsNone(read_plate(plate('X'),letter_model=model)[0])

    def test_template_validation_and_language_conflict(self):
        model=build_letter_model([('А',plate('A')),('В',plate('B'))],'rus')
        invalid=copy.deepcopy(model);invalid['templates'][0]['mask'][0]='x'*64
        with self.assertRaises(ValueError):validate_letter_model(invalid)
        invalid=copy.deepcopy(model);invalid['templates'][0]['code']='Г'
        with self.assertRaises(ValueError):validate_letter_model(invalid)
        with self.assertRaises(ValueError):read_plate(plate('A'),language='eng',letter_model=model)
        for invalid in (None,[],{**model,'templates':[None,None]},
                        {**model,'templates':[{'code':'А'},{'code':'В'}]}):
            with self.subTest(model=invalid),self.assertRaises(ValueError):validate_letter_model(invalid)

    def test_red_valve_touching_frame_does_not_hide_the_letter(self):
        model=build_letter_model([('А',plate('A')),('В',plate('B'))],'rus')
        image=np.full((180,230,3),190,np.uint8);image[:,:180]=plate('A')
        cv2.circle(image,(195,90),28,(70,30,140),-1)
        value,_,_=read_plate(image,letter_model=model)
        self.assertEqual(value,dict(code='А',language='rus'))
        self.assertIsNone(read_plate(np.concatenate([plate('A'),plate('B')],axis=1),letter_model=model)[0])

    def test_distorted_inner_frame_does_not_clip_the_letter(self):
        image = np.full((180,180,3), 190, np.uint8)
        cv2.rectangle(image, (10,10), (170,170), (70,30,140), -1)
        cv2.fillConvexPoly(image, np.array([[20,110],[160,20],[160,160],[20,160]]), (190,190,190))
        cv2.circle(image, (110,110), 27, (15,15,15), -1)
        rois = plate_rois(image, camera=True)
        self.assertEqual(len(rois), 1)
        ink = cv2.cvtColor(rois[0][1], cv2.COLOR_BGR2GRAY) < 40
        y, x = np.where(ink)
        self.assertLess(abs((x.max()-x.min())/(y.max()-y.min())-1), .1)

    def test_imports_preserve_the_selected_python_environment(self):
        command='import sys,cv2,numpy,av; before=list(sys.path); import offline,h264_input; assert sys.path==before'
        result=subprocess.run([sys.executable,'-c',command], cwd=Path(__file__).resolve().parent, capture_output=True, text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_single_letter_mode_does_not_truncate_a_two_letter_code(self):
        model=build_letter_model([('А',plate('A')),('В',plate('B'))],'rus')
        self.assertIsNone(read_plate(plate('AB'),letter_model=model)[0])

    def test_ocr_does_not_infer_an_alphabet(self):
        with patch('region_readers.ocr',return_value=dict(normalized='A',score=99)):
            value,reason,details=read_plate(plate('A'),tesseract='unused')
            self.assertIsNone(value)
            self.assertEqual(reason,'alphabet_unconfirmed')
            self.assertEqual(len(details['alternatives']),2)

    def test_only_three_cyrillic_letters_are_accepted(self):
        for code in ('А','Б','В','Г','A','B','AB','1',''):
            with self.subTest(code=code),patch('region_readers.ocr',return_value=dict(normalized=code,score=99)):
                value,_,_=read_plate(plate('A'),language='rus',tesseract='unused')
                self.assertEqual(value,dict(code=code,language='rus') if code in ('А','Б','В') else None)
        model=build_letter_model([('А',plate('A')),('В',plate('B'))],'rus')
        for code in ('Г','A','B'):
            invalid=copy.deepcopy(model);invalid['templates'][0]['code']=code
            with self.subTest(template=code),self.assertRaises(ValueError):validate_letter_model(invalid)

    def test_gauge_has_three_outcomes_including_unreadable_roi(self):
        for sector,expected in [('red','red'),('green','green'),(None,'undetermined'),('both','undetermined')]:
            im=dial(sector);height,width=im.shape[:2]
            detection=dict(name='gauge',confidence=.9,corners=[[0,0],[width,0],[width,height],[0,height]])
            with self.subTest(sector=sector):
                reading=read_detections(im,[detection])['readings'][0]
                self.assertEqual(reading['outcome'],expected)
                self.assertEqual(reading['value'],dict(sector=sector) if expected!='undetermined' else None)
        tiny=dict(name='gauge',confidence=.9,corners=[[0,0],[2,0],[2,2],[0,2]])
        self.assertEqual(read_detections(dial(),[tiny])['readings'][0]['outcome'],'undetermined')

    def test_aruco_ids_are_not_limited_to_recorded_one_two_three(self):
        for profile,ident in [('DICT_6X6_50',i) for i in range(50)]+[('DICT_6X6_250',249)]:
            dictionary=cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco,profile))
            code=cv2.aruco.generateImageMarker(dictionary,ident,160)
            code=cv2.copyMakeBorder(code,30,30,30,30,cv2.BORDER_CONSTANT,value=255)
            with self.subTest(dictionary=profile,id=ident):
                value,_,_=read_marker(cv2.cvtColor(code,cv2.COLOR_GRAY2BGR),profile)
                self.assertEqual(value,dict(dictionary=profile,id=ident))

    def test_strict_marker_and_unconfirmed_dictionary(self):
        code=cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_50),23,160)
        code=cv2.copyMakeBorder(code,30,30,30,30,cv2.BORDER_CONSTANT,value=255)
        image=cv2.cvtColor(code,cv2.COLOR_GRAY2BGR)
        value,reason,_=read_marker(image,'DICT_6X6_50')
        self.assertEqual(value,dict(dictionary='DICT_6X6_50',id=23))
        value,reason,details=read_marker(image)
        self.assertIsNone(value)
        self.assertEqual(reason,'dictionary_unconfirmed')
        self.assertTrue(details['alternatives'])
        image[40:110,40:110]=255
        self.assertIsNone(read_marker(image,'DICT_6X6_50')[0])

    def test_marker_scales_agree_or_abstain_and_never_hide_two_subjects(self):
        image = np.full((100,100,3), 255, np.uint8)
        first = dict(dictionary='DICT_6X6_50', id=7)
        other = dict(dictionary='DICT_6X6_50', id=8)
        for attempts, expected in [([[first],[],[first],[],[],[]], first),
                                   ([[first],[],[],[other],[],[]], None),
                                   ([[first,first],[],[],[],[],[]], None),
                                   ([[],[],[],[],[first],[]], first)]:
            with self.subTest(attempts=attempts), patch('region_readers.markers',side_effect=attempts) as detector:
                value, reason, details = read_marker(image, 'DICT_6X6_50')
                self.assertEqual(value, expected)
                self.assertEqual([c.args[0].shape[0] for c in detector.call_args_list], [100,200,400]*2)
                self.assertTrue(all(c.kwargs['strict'] for c in detector.call_args_list))
                if expected is None:
                    self.assertEqual(reason, 'marker_subject_ambiguous')

    def test_marker_reader_keeps_native_pixels_before_enlargement(self):
        image = np.full((100,100,3), 255, np.uint8)
        found = dict(name='aruco',confidence=.9,corners=[[0,0],[100,0],[100,100],[0,100]])
        with patch('region_readers.read_marker',return_value=(None,'marker_unreadable',{})) as reader:
            result = read_detections(image,[found],dictionary='DICT_6X6_50')
        self.assertEqual(reader.call_args.args[0].shape, image.shape)
        self.assertEqual(result['readings'][0]['reader_scale'], 1)

    def test_qr_is_not_aruco(self):
        code=cv2.QRCodeEncoder_create().encode('RTK inspection')
        code=cv2.resize(code,(232,232),interpolation=cv2.INTER_NEAREST)
        code=cv2.copyMakeBorder(code,20,20,20,20,cv2.BORDER_CONSTANT,value=255)
        self.assertIsNone(read_marker(cv2.cvtColor(code,cv2.COLOR_GRAY2BGR),'DICT_6X6_50')[0])

    def test_roi_validation_clipping_and_unchanged_pixels(self):
        im=np.full((100,100,3),127,np.uint8);before=im.copy()
        detection=dict(name='gauge',confidence=.9,corners=[[-50,-50],[5,-50],[5,5],[-50,5]])
        result=read_detections(im,[detection])
        self.assertIsNone(result['readings'][0]['value'])
        self.assertTrue(all(v>=0 for v in result['readings'][0]['roi_xyxy']))
        self.assertFalse(result['confirmed'])
        self.assertEqual(result['frame_id'],hashlib.sha256(canonical(list(im.shape)).encode('ascii')+im.tobytes()).hexdigest())
        np.testing.assert_array_equal(im,before)
        for mutation in [dict(confidence=float('nan')),dict(corners=[[float('nan'),0]]*4),dict(name='unknown')]:
            with self.subTest(mutation=mutation),self.assertRaises(ValueError):
                read_detections(im,[{**detection,**mutation}])
        with self.assertRaises(ValueError):read_detections(im,[detection]*51)
        with self.assertRaises(ValueError):read_detections(im,[],dictionary=42)

    def test_gauge_remains_unbound_and_animals_are_ignored(self):
        im=dial('red');H,W=im.shape[:2]
        detection=dict(name='gauge',confidence=.9,corners=[[0,0],[W,0],[W,H],[0,H]])
        result=read_detections(im,[detection,{**detection,'name':'deer'}])
        self.assertEqual(len(result['readings']),1)
        self.assertEqual(result['readings'][0]['value'],dict(sector='red'))
        self.assertIsNone(result['readings'][0]['diagnostics']['marker_binding'])

    def test_marker_values_work_with_existing_confirmation_and_conflict(self):
        dictionary=cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_50)
        def frame(ident,variant):
            code=cv2.aruco.generateImageMarker(dictionary,ident,160)
            code=cv2.copyMakeBorder(code,30,30,30,30,cv2.BORDER_CONSTANT,value=255)
            im=cv2.cvtColor(code,cv2.COLOR_GRAY2BGR)
            im[0,variant]=variant
            detection=dict(name='aruco',confidence=.9,corners=[[30,30],[190,30],[190,190],[30,190]])
            return read_detections(im,[detection],dictionary='DICT_6X6_50')
        first=frame(7,0)
        session=Confirmation(dict(run_id='r',inspection_id='i',asset_id='a',subject_id='m'),'marker',first['reader_profile_sha256'])
        for index in range(3):
            result=frame(7,index)
            self.assertEqual(result['reader_profile_sha256'],first['reader_profile_sha256'])
            event=session.update(result['frame_id'],index*250,result['readings'][0]['value'])
        self.assertEqual(event['current']['status'],'confirmed')
        other=frame(23,4)
        event=session.update(other['frame_id'],750,other['readings'][0]['value'])
        self.assertEqual(event['current']['status'],'conflict')
