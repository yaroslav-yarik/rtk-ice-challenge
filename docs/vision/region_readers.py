"""Read single-frame candidates inside gauge/nameplate/aruco detections, locally."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import time

from offline import cv2, np, color_masks, gauges, markers, ocr, plate_rois, read_image
from series import canonical

ALPHABETS = dict(rus='АБВ')
READER_CODE_SHA256 = hashlib.sha256(Path(__file__).read_bytes() + Path(gauges.__code__.co_filename).read_bytes()).hexdigest()


def letter_mask(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if int(gray.max()) - int(gray.min()) < 40:
        return None
    mask = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    mask[color_masks(image, camera=True)[0]] = 0
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    if count <= 1:
        return None
    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    x, y, width, height, area = stats[index]
    if min(width, height) < 5 or not .08 < area / mask.size < .8:
        return None
    substantial = 0
    for sx,sy,sw,sh,sa in stats[1:]:
        edge = sx <= 1 or sy <= 1 or sx+sw >= mask.shape[1]-1 or sy+sh >= mask.shape[0]-1
        border_strip = edge and min(sw,sh) < max(sw,sh)*.25
        substantial += sa >= area*.2 and not border_strip
    if substantial > 1:
        return None
    glyph = (labels[y:y+height, x:x+width] == index).astype(np.uint8)
    scale = 56 / max(width, height)
    glyph = cv2.resize(glyph, (max(1, round(width*scale)), max(1, round(height*scale))), interpolation=cv2.INTER_NEAREST)
    canvas = np.zeros((64, 64), np.uint8)
    a, b = (64-glyph.shape[1])//2, (64-glyph.shape[0])//2
    canvas[b:b+glyph.shape[0], a:a+glyph.shape[1]] = glyph
    return canvas


def validate_letter_model(model):
    if not isinstance(model, dict) or model.get('schema') != 'rtk.vision.letter-templates/0.1' or model.get('language') not in ALPHABETS:
        raise ValueError('Invalid letter model profile')
    templates = model.get('templates')
    if not isinstance(templates, list) or not 2 <= len(templates) <= 128:
        raise ValueError('Expected bounded letter templates')
    for item in templates:
        if not isinstance(item, dict) or not isinstance(item.get('code'), str) or len(item['code']) != 1 or item['code'] not in ALPHABETS[model['language']]:
            raise ValueError('Template label must be one letter')
        rows = item.get('mask')
        if not isinstance(rows, list) or len(rows) != 64 or any(not isinstance(r, str) or len(r) != 64 or set(r)-{'0','1'} for r in rows):
            raise ValueError('Invalid binary glyph template')
        if not any('1' in r for r in rows):
            raise ValueError('Empty glyph template')
    if len({t['code'] for t in templates}) < 2:
        raise ValueError('Need distinct letter classes for ambiguity check')


def build_letter_model(examples, language):
    """Examples are explicit (letter, BGR plate crop) pairs; keep resulting pixels private."""
    model = dict(schema='rtk.vision.letter-templates/0.1', language=language, templates=[])
    for code, image in examples:
        scale = min(4., 420/max(image.shape[:2]))
        image = cv2.resize(image,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
        rois = plate_rois(image, camera=True)
        if len(rois) != 1:
            raise ValueError('Training example needs one readable frame')
        glyph = letter_mask(rois[0][1])
        if glyph is None:
            raise ValueError('Training example has no clear glyph')
        model['templates'].append(dict(code=code, mask=[''.join(map(str, row)) for row in glyph],
                                       example_pixel_sha256=hashlib.sha256(image.tobytes()).hexdigest()))
    validate_letter_model(model)
    return model


def glyph_holes(glyph):
    contours, hierarchy = cv2.findContours(glyph*255, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return 0
    return sum(hierarchy[0][i][3] >= 0 and cv2.contourArea(c) >= max(10, glyph.sum()*.01) for i,c in enumerate(contours))


def template_letter(glyph, model):
    scores = {}
    holes = glyph_holes(glyph)
    for item in model['templates']:
        template = np.array([[c == '1' for c in row] for row in item['mask']], np.uint8)
        # Frame corner ordering can differ by quarter turn for diamond-shaped cards.
        score = max(2 * np.minimum(np.rot90(glyph, k), template).sum() / (glyph.sum()+template.sum()) for k in range(4))
        score = (score + .25*(holes == glyph_holes(template))) / 1.25
        scores[item['code']] = max(scores.get(item['code'], 0), float(score))
    ranked = sorted(scores.items(), key=lambda p: -p[1])
    code, score = ranked[0]
    accepted = score >= .88 and score-ranked[1][1] >= .06
    return code if accepted else None, dict(score=score, margin=score-ranked[1][1], scores=scores, holes=int(holes), score_kind='glyph_dice_and_topology_not_probability')


def read_plate(image, *, language=None, tesseract=None, letter_model=None):
    if language is not None and language not in ALPHABETS:
        raise ValueError('Expected rus for А/Б/В or discovery mode')
    if letter_model is not None:
        validate_letter_model(letter_model)
        if language is not None and language != letter_model['language']:
            raise ValueError('Letter model language conflicts with requested profile')
        language = letter_model['language']
    rois = plate_rois(image, camera=True)
    if len(rois) != 1:
        return None, 'plate_frame_unreadable', {}
    crop = rois[0][1]
    diagnostics = dict(corners=rois[0][0])
    glyph = letter_mask(crop)
    if glyph is None:
        return None, 'letter_unreadable', diagnostics
    if letter_model is not None:
        code, match = template_letter(glyph, letter_model)
        diagnostics.update(template=match, alphabet=sorted({t['code'] for t in letter_model['templates']}))
        if code:
            return dict(code=code, language=language), 'single_frame', diagnostics
        # A closed template alphabet must abstain, rather than force an OCR guess into a known class.
        return None, 'letter_template_ambiguous', diagnostics
    if not tesseract:
        return None, 'ocr_unavailable', diagnostics
    alternatives = []
    try:
        for lang in ([language] if language else ('eng', 'rus')):
            alternatives.append(ocr(crop, tesseract, lang, psm=10))
    except (OSError, subprocess.SubprocessError):
        return None, 'ocr_error', diagnostics
    diagnostics['alternatives'] = alternatives
    if not language:
        return None, 'alphabet_unconfirmed', diagnostics
    candidate = alternatives[0]
    code = candidate['normalized']
    if len(code) != 1 or code not in ALPHABETS[language] or candidate['score'] < 80:
        return None, 'ocr_no_reliable_letter', diagnostics
    return dict(code=code, language=language), 'single_frame', diagnostics


def read_marker(image, dictionary=None):
    scales = [1] if not dictionary else [s for s in (1, 2, 4) if s == 1 or max(image.shape[:2])*s <= 500]
    variants = [('original', image)]
    if dictionary:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        variants.append(('otsu', cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]))
    attempts, decoded = [], []
    for thresholding, variant in variants:
        for scale in scales:
            crop = variant if scale == 1 else cv2.resize(variant, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            attempt = markers(crop, dictionary, strict=True)
            attempts.append(attempt)
            if attempt:
                decoded.append(dict(scale=scale, thresholding=thresholding))
    found = [m for attempt in attempts for m in attempt]
    alternatives = sorted({(m['dictionary'], m['id']) for m in found})
    diagnostics = dict(alternatives=[dict(dictionary=d, id=i) for d, i in alternatives],
                       decoded_variants=decoded)
    if not dictionary:
        return None, 'dictionary_unconfirmed' if found else 'marker_unreadable', diagnostics
    if len(alternatives) != 1 or any(len(attempt) > 1 for attempt in attempts):
        return None, 'marker_subject_ambiguous' if found else 'marker_unreadable', diagnostics
    return dict(dictionary=dictionary, id=found[0]['id']), 'single_frame', diagnostics


def read_detections(image, detections, *, dictionary=None, language=None, tesseract=None, letter_model=None):
    if not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError('Expected uint8 BGR frame')
    if not 1 <= image.shape[0]*image.shape[1] <= 2_000_000 or max(image.shape[:2]) > 4096:
        raise ValueError('Frame outside two-megapixel reader limit')
    if not isinstance(detections, list) or len(detections) > 50:
        raise ValueError('Expected at most50 detections')
    if dictionary is not None and (not isinstance(dictionary,str) or not dictionary.startswith('DICT_') or not isinstance(getattr(cv2.aruco,dictionary,None),int)):
        raise ValueError('Invalid ArUco dictionary profile')
    if language is not None and language not in ALPHABETS:
        raise ValueError('Invalid letter language profile')
    if letter_model is not None:
        validate_letter_model(letter_model)
        if language is not None and language != letter_model['language']:
            raise ValueError('Letter model language conflicts with requested profile')
    output = []
    for index, item in enumerate(detections):
        name = item['name']
        if name in ('deer', 'bear'):
            continue
        if name not in ('gauge', 'nameplate', 'aruco'):
            raise ValueError('Unknown detector class')
        score = item['confidence']
        if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError('Invalid detector confidence')
        points = np.asarray(item['corners'], dtype=float)
        if points.shape != (4,2) or not np.isfinite(points).all():
            raise ValueError('Expected four finite detector corners')
        start = time.perf_counter()
        minimum, maximum = points.min(axis=0), points.max(axis=0)
        pad = max(3, round(min(maximum-minimum)*.06))
        a,b = np.clip(np.floor(minimum-pad),[0,0],[image.shape[1],image.shape[0]]).astype(int)
        c,d = np.clip(np.ceil(maximum+pad),[0,0],[image.shape[1],image.shape[0]]).astype(int)
        reading = dict(detection_index=index, name=name, detection_confidence=score,
                       roi_xyxy=[int(a),int(b),int(c),int(d)], state='unknown', value=None,
                       reason='roi_too_small', diagnostics={})
        minimum_side = 24 if name == 'nameplate' else 32
        if c-a >= minimum_side and d-b >= minimum_side:
            crop = image[b:d,a:c].copy()
            # ArUco needs the native pixels too: enlarging alone can break its adaptive threshold.
            scale = 1. if name == 'aruco' else min(4., 420/max(crop.shape[:2]))
            crop = cv2.resize(crop,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
            reading['reader_scale'] = scale
            if name == 'nameplate':
                value, reason, details = read_plate(crop, language=language, tesseract=tesseract, letter_model=letter_model)
            elif name == 'aruco':
                value, reason, details = read_marker(crop, dictionary)
            else:
                candidates = gauges(crop,camera=True)
                details = dict(candidates=candidates, marker_binding=None)
                value = dict(sector=candidates[0]['sector']) if len(candidates)==1 and candidates[0]['sector'] else None
                reason = 'single_frame_unbound_gauge' if value else candidates[0]['reason'] if len(candidates)==1 else 'gauge_unreadable'
            reading.update(value=value,reason=reason,diagnostics=details,state='candidate' if value else 'unknown')
        if name == 'gauge':
            reading['outcome'] = reading['value']['sector'] if reading['value'] else 'undetermined'
        reading['processing_ms'] = round((time.perf_counter()-start)*1000,3)
        output.append(reading)
    shape = canonical(list(image.shape))
    profile = dict(dictionary=dictionary,language=letter_model['language'] if letter_model else language,
                   letter_model_sha256=hashlib.sha256(canonical(letter_model).encode('utf-8')).hexdigest() if letter_model else None,
                   reader_code_sha256=READER_CODE_SHA256,opencv=cv2.__version__,numpy=np.__version__,
                   ocr_mode='templates' if letter_model else 'tesseract' if tesseract else 'none')
    return dict(schema='rtk.vision.regions/0.1', mode='single_frame_candidates', confirmed=False,
                frame_id=hashlib.sha256(shape.encode('ascii')+image.tobytes()).hexdigest(),
                reader_profile=profile,reader_profile_sha256=hashlib.sha256(canonical(profile).encode('utf-8')).hexdigest(),
                dictionary_profile=dictionary,language_profile=letter_model['language'] if letter_model else language,
                readings=output, warnings=['no_temporal_confirmation','gauge_marker_binding_unverified','raw_id_is_not_official_number'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image',type=Path)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument('--detections',type=Path)
    sources.add_argument('--weights',type=Path)
    parser.add_argument('--dictionary')
    parser.add_argument('--language',choices=tuple(ALPHABETS))
    parser.add_argument('--letter-model',type=Path)
    parser.add_argument('--tesseract',type=Path)
    parser.add_argument('--out',type=Path,required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise FileExistsError(args.out)
    for path in (args.detections,args.letter_model):
        if path is not None and path.stat().st_size > 2_000_000:
            raise ValueError('Reader JSON input exceeds two megabytes')
    image = read_image(args.image)
    if image.shape[0]*image.shape[1] > 2_000_000:
        raise ValueError('Frame outside two-megapixel reader limit')
    if args.detections:
        found = json.loads(args.detections.read_text(encoding='utf-8'))
    else:
        if not args.weights.is_file():
            raise FileNotFoundError(args.weights)
        os.environ['YOLO_CONFIG_DIR'] = str(args.out.resolve().parent/'ultralytics-settings')
        os.environ['YOLO_OFFLINE'] = 'true'
        os.environ['YOLO_AUTOINSTALL'] = 'False'
        from ultralytics import YOLO, settings
        settings.update({k:False for k in ('sync','wandb','comet','clearml','dvc','mlflow','raytune','tensorboard')})
        model = YOLO(str(args.weights.resolve()))
        if model.task != 'detect' or model.names != {0:'gauge',1:'nameplate',2:'aruco',3:'deer',4:'bear'}:
            raise ValueError('CLI requires the five-class detect model')
        pred = model.predict(image,imgsz=480,conf=.35,iou=.5,device='cpu',save=False,verbose=False)[0]
        found = []
        for box,cls,confidence in zip(pred.boxes.xyxy.cpu().tolist(),pred.boxes.cls.int().tolist(),pred.boxes.conf.tolist()):
            a,b,c,d = box
            found.append(dict(name=model.names[cls],confidence=confidence,corners=[[a,b],[c,b],[c,d],[a,d]]))
    letters = json.loads(args.letter_model.read_text(encoding='utf-8')) if args.letter_model else None
    result = read_detections(image,found,dictionary=args.dictionary,language=args.language,
                             tesseract=args.tesseract,letter_model=letters)
    result['source_image_sha256'] = hashlib.sha256(args.image.read_bytes()).hexdigest()
    with args.out.open('x',encoding='utf-8') as stream:
        stream.write(json.dumps(result,indent=2,ensure_ascii=True)+'\n')
    print(str(args.out))


if __name__ == '__main__':
    main()
