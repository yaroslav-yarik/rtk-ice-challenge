"""Run the snow detector and inspect its crops in a video or image, offline."""

import argparse
import json
import os
from pathlib import Path

import cv2
import numpy as np

from offline import gauges
from region_readers import read_detections
from snow_animals import FEATURE_SIZE, read_animal
from snow_valve import read_valve


READERS = {'gauge', 'nameplate', 'aruco'}


def crop_box(frame, box):
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = map(round, box)
    return frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]


def read_snow_gauge(crop):
    if crop.size == 0 or crop.shape[1] < 25 or crop.shape[0] < 15:
        return None, 'roi_too_small', False
    hue, saturation, brightness = cv2.split(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV))
    red_y, red_x = np.where((saturation > 80) & (brightness > 45) & ((hue < 16) | (hue > 155)))
    green_y, green_x = np.where((saturation > 80) & (brightness > 35) & (hue > 60) & (hue < 115))
    if min(len(red_x), len(green_x)) < 8:
        return None, 'gauge_colours_unreadable', False
    angle = np.degrees(np.arctan2(np.median(red_y)-np.median(green_y),
                                  np.median(red_x)-np.median(green_x)))
    # Rotate to make the semicircle level, then reuse the existing pointer reader.
    if abs(angle) > 85:
        return None, 'gauge_orientation_unreadable', False
    scale = min(8, 320 / max(crop.shape[:2]))
    face = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    bg = (200, 200, 200)
    face = cv2.copyMakeBorder(face, 48, 96, 48, 48, cv2.BORDER_CONSTANT, value=bg)
    height, width = face.shape[:2]
    transform = cv2.getRotationMatrix2D((width/2, height/2), angle, 1)
    aligned = cv2.warpAffine(face, transform, (width, height), borderValue=bg)
    candidates = gauges(aligned, camera=True)
    if len(candidates) != 1:
        return None, 'gauge_unreadable', False
    candidate = candidates[0]
    sector = candidate['sector']
    if sector:
        return dict(sector=sector), 'single_frame_unbound_gauge', False
    return None, candidate['reason'], (candidate['reason'] == 'boundary'
                                       and candidate.get('boundary_arrow_verified') is True)


def verified_boundary(reading):
    candidates = reading.get('diagnostics', {}).get('candidates', [])
    return (reading.get('reason') == 'boundary' and len(candidates) == 1
            and candidates[0].get('boundary_arrow_verified') is True)


def read_objects(frame, detections, letter_model, animal_model=None):
    output = []
    assembly_boxes = [box for name, confidence, box in detections if name == 'assembly' and confidence >= .25]
    for name, confidence, box in detections:
        x1, y1, x2, y2 = box
        corners = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        if name == 'animal' and confidence < .35:
            continue
        # A small dial can get a weak score in a full frame. Require support from the assembly and the dial reader.
        weak = confidence < .25
        if weak:
            cx, cy = (x1+x2)/2, (y1+y2)/2
            covering = sum(a <= cx <= c and b <= cy <= d for a, b, c, d in assembly_boxes)
            if name != 'gauge' or covering != 1:
                continue
        result = dict(name=name, confidence=round(confidence, 4), box_xyxy=box, value=None)
        if name in READERS:
            reading = read_detections(frame, [dict(name=name, confidence=confidence, corners=corners)],
                                      dictionary='DICT_6X6_50', letter_model=letter_model)['readings'][0]
            result.update(value=reading['value'], reason=reading['reason'])
            if name == 'gauge':
                value, reason, aligned_boundary = read_snow_gauge(crop_box(frame, box))
                boundary = verified_boundary(reading)
                direct_sector = 'boundary' if boundary else (reading['value'] or {}).get('sector')
                aligned_sector = 'boundary' if aligned_boundary else (value or {}).get('sector')
                if direct_sector and aligned_sector and direct_sector != aligned_sector:
                    result.update(value=None, reason='gauge_readers_disagree')
                    boundary = False
                elif aligned_sector or not direct_sector:
                    result.update(value=value, reason=reason)
                    boundary = aligned_boundary
                if boundary:
                    result['diagnostics'] = {'candidates': [{'boundary_arrow_verified': True}]}
        elif name == 'valve':
            pad = max(4, round(.18 * max(x2-x1, y2-y1)))
            result['value'] = read_valve(frame, (x1-pad, y1-pad, x2+pad, y2+pad))
        elif name == 'animal' and animal_model is not None:
            result['value'] = read_animal(crop_box(frame, box), animal_model)
        elif name == 'assembly':
            result['value'] = dict(object_indices=[])
        if weak and result['value'] is None and not verified_boundary(result):
            continue
        output.append(result)

    for index, result in enumerate(output):
        if result['name'] not in READERS | {'valve'}:
            continue
        x1, y1, x2, y2 = result['box_xyxy']
        x, y = (x1+x2)/2, (y1+y2)/2
        if result['name'] == 'valve' and result['value'] is not None:
            x, y = result['value']['center_px']
        assemblies = [item for item in output if item['name'] == 'assembly'
                      and item['box_xyxy'][0] <= x <= item['box_xyxy'][2]
                      and item['box_xyxy'][1] <= y <= item['box_xyxy'][3]]
        if len(assemblies) == 1:
            assemblies[0]['value']['object_indices'].append(index)
    return output


def load_animal_model(path):
    with np.load(path, allow_pickle=False) as data:
        features, labels = data.get('features'), data.get('labels')
        if (features is None or labels is None or features.ndim != 2 or features.shape[1] != FEATURE_SIZE
                or labels.shape != (len(features),) or set(labels) != {'deer', 'wolf'}
                or not np.isfinite(features).all()):
            raise ValueError('Invalid wolf/deer classifier')
        return features, labels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--weights', type=Path, required=True)
    parser.add_argument('--animal-model', type=Path)
    parser.add_argument('--every', type=int, default=30, help='Inspect every Nth video frame')
    parser.add_argument('--device', default='cpu')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.every < 1:
        parser.error('--every must be positive')
    weights = args.weights.resolve(strict=True)
    source = args.source.resolve(strict=True)
    os.environ.update(YOLO_OFFLINE='true', YOLO_AUTOINSTALL='False', WANDB_MODE='disabled')

    from ultralytics import YOLO
    model = YOLO(str(weights), task='detect')
    letter_path = Path(__file__).parent / 'models/letters-rus-ABV-v2.json'
    letter_model = json.loads(letter_path.read_text(encoding='utf-8'))
    try:
        animal_model = load_animal_model(args.animal_model) if args.animal_model else None
    except ValueError as error:
        parser.error(str(error))
    with args.out.open('x', encoding='utf-8') as output:
        for index, frame in enumerate(model.predict(source=str(source), imgsz=480, conf=.045, max_det=50,
                                                    device=args.device, stream=True, vid_stride=args.every,
                                                    verbose=False)):
            boxes = frame.boxes.xyxy.cpu().tolist()
            labels = frame.boxes.cls.int().cpu().tolist()
            scores = frame.boxes.conf.cpu().tolist()
            detections = [(frame.names[label], score, box) for label, score, box in zip(labels, scores, boxes)]
            readings = read_objects(frame.orig_img, detections, letter_model, animal_model)
            output.write(json.dumps(dict(sample=index, objects=readings), ensure_ascii=False) + '\n')


if __name__ == '__main__':
    main()
