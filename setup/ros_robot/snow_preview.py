"""Passive snow-field readers and overlay for the standard vision preview."""

import json

import cv2

from inspect_snow import load_animal_model, read_objects, verified_boundary


SNOW_NAMES = ['gauge', 'nameplate', 'aruco', 'valve', 'assembly', 'animal']
COLOURS = dict(gauge=(110, 230, 120), nameplate=(255, 164, 232), aruco=(228, 229, 108),
               valve=(91, 128, 255), assembly=(250, 176, 147), animal=(109, 212, 255))


class SnowReaders:
    def __init__(self, names, letter_model, animal_model):
        if names != dict(enumerate(SNOW_NAMES)):
            raise ValueError('Expected the six-class snow detector')
        self.letters = json.loads(letter_model.read_text(encoding='utf-8'))
        self.animals = load_animal_model(animal_model)

    def predict(self, image, detections):
        boxes = [(item['name'], item['confidence'],
                  [*item['corners'].min(axis=0).tolist(), *item['corners'].max(axis=0).tolist()])
                 for item in detections]
        return read_objects(image, boxes, self.letters, self.animals)


def annotate_snow(image, objects, elapsed_ms):
    canvas = image.copy()
    font = cv2.FONT_HERSHEY_SIMPLEX
    for item in objects:
        x1, y1, x2, y2 = (round(value) for value in item['box_xyxy'])
        name, value = item['name'], item['value'] or {}
        colour = COLOURS[name]
        label = value.get('species', name)
        reading = value.get('sector', value.get('id', value.get('code')))
        if name == 'gauge' and verified_boundary(item):
            label += ' boundary'
            colour = (0, 200, 255)
        if reading is not None:
            label += ' ' + str(reading).translate(str.maketrans('АБВ', 'ABV'))
        cv2.rectangle(canvas, (x1, y1), (x2, y2), colour, 1, cv2.LINE_AA)
        cv2.putText(canvas, label, (max(0, x1), max(34, y1-4)), font, .48, colour, 1, cv2.LINE_AA)
        if 'center_px' in value:
            center = tuple(round(pixel) for pixel in value['center_px'])
            cv2.drawMarker(canvas, center, colour, cv2.MARKER_CROSS, 13, 2, cv2.LINE_AA)
    cv2.putText(canvas, f'SNOW | {len(objects)} objects | {elapsed_ms:.0f} ms',
                (12, 24), font, .62, (0, 240, 255), 2, cv2.LINE_AA)
    return canvas
