"""Reader candidates and optional per-object majority summaries, never mission results."""
import json
from pathlib import Path
import cv2
import numpy as np
from functools import lru_cache
from PIL import Image, ImageDraw, ImageFont
from region_readers import read_detections, validate_letter_model


class Readers:
    def __init__(self, letter_model):
        path = Path(letter_model)
        if path.stat().st_size > 2_000_000:
            raise ValueError('Letter model exceeds two megabytes')
        self.letters = json.loads(path.read_text(encoding='utf-8'))
        validate_letter_model(self.letters)

    def predict(self, image, found):
        # shortcut: dictionary inferred from recorded field samples; confirm against physical markers.
        return read_detections(image, found, dictionary='DICT_6X6_50',
                               language='rus', letter_model=self.letters)


@lru_cache(maxsize=1)
def preview_font():
    for name in ('DejaVuSans.ttf', 'C:/Windows/Fonts/arial.ttf'):
        try:
            return ImageFont.truetype(name, 20)
        except OSError:
            pass
    raise RuntimeError('A Cyrillic font is required: install fonts-dejavu-core')


def reading_lines(regions):
    lines = []
    for item in regions['readings']:
        result = item.get('object_result')
        value = result['value'] if result and result['status'] == 'final' else item['value']
        if item['name'] == 'nameplate':
            text = 'Табличка: ' + (value['code'] if value else 'не прочитана')
        elif item['name'] == 'aruco':
            text = 'ArUco ID (6x6_50): ' + (str(value['id']) if value else 'не прочитан')
        else:
            outcome = value['sector'] if value else 'undetermined'
            text = 'Манометр: ' + {'red': 'красный', 'green': 'зелёный',
                                      'undetermined': 'стрелка не определена'}[outcome]
            dials = item.get('diagnostics', {}).get('candidates', [])
            if (not result or result['status'] != 'final') and item.get('reason') == 'boundary' and len(dials) == 1 and dials[0].get('boundary_arrow_verified'):
                text = 'Манометр: между красным и зелёным'
        identity = ' #' + str(item['detection_index']+1) if 'detection_index' in item else ''
        if result:
            if result['status'] == 'final':
                prefix = 'Итог объекта ' + str(result['object_id'])
            elif result['status'] == 'collecting':
                prefix = 'Объект ' + str(result['object_id']) + ': собираю'
            else:
                prefix = 'Объект не сопоставлен'
        else:
            prefix = 'Кандидат'
        lines.append(prefix + identity + ' — ' + text)
    return lines


def annotate_readings(canvas, regions):
    lines = reading_lines(regions)
    if not lines:
        return canvas
    for item in regions['readings']:
        if item['name'] != 'gauge':
            continue
        candidates = item.get('diagnostics', {}).get('candidates', [])
        if len(candidates) != 1 or 'pointer_angle_deg' not in candidates[0]:
            continue
        dial = candidates[0]
        scale = item['reader_scale']
        origin = np.array(item['roi_xyxy'][:2], dtype=float)
        center = origin + np.array(dial['center']) / scale
        angle = np.deg2rad(dial['pointer_angle_deg'])
        end = center + .8*dial['radius_px']/scale * np.array([np.cos(angle), np.sin(angle)])
        cv2.arrowedLine(canvas, tuple(np.rint(center).astype(int)), tuple(np.rint(end).astype(int)),
                        (255,255,0), 1, tipLength=.2)
    image = Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(image)
    font = preview_font()
    visible = lines[:max(0, (canvas.shape[0]-42)//28)]
    width = min(canvas.shape[1], max(draw.textbbox((0,0), line, font=font)[2] for line in lines)+24)
    draw.rectangle((0,30,width,40+28*len(visible)), fill=(0,0,0))
    for index, line in enumerate(visible):
        draw.text((12,35+index*28), line, font=font, fill=(255,240,0))
    return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
