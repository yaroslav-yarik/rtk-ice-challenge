"""Local single-frame prototype. No robot, ROS, network, or temporal confirmation."""
import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import unicodedata

import cv2
import numpy as np


def read_image(path):
    data = Path(path).read_bytes()
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f'Cannot decode image: {path}')
    if image.shape[0] * image.shape[1] > 20_000_000:
        raise ValueError('Image exceeds prototype limit of 20 megapixels')
    return image


def write_image(path, image):
    ok, data = cv2.imencode('.png', image)
    if not ok:
        raise ValueError('PNG encoding failed')
    Path(path).write_bytes(data.tobytes())


def color_masks(image, *, camera=False):
    """Camera thresholds are only for isolated printed-card ROIs, not full-scene search."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    chromatic = (s > (60 if camera else 100)) & (v > (50 if camera else 80))
    red = ((h < (18 if camera else 12)) | (h > (150 if camera else 170))) & chromatic
    green = (h > 35) & (h < (100 if camera else 95)) & chromatic
    return red, green


def markers(image, dictionary=None, *, strict=False):
    if dictionary is not None and (not isinstance(dictionary, str) or not dictionary.startswith('DICT_') or
                                   not isinstance(getattr(cv2.aruco, dictionary, None), int)):
        raise ValueError(f'Unknown OpenCV dictionary: {dictionary}')
    names = [dictionary] if dictionary else sorted(
        n for n in dir(cv2.aruco) if n.startswith('DICT_') and
        isinstance(getattr(cv2.aruco, n), int) and n == n.upper())
    found = []
    for name in names:
        parameters = cv2.aruco.DetectorParameters()
        if strict:
            parameters.errorCorrectionRate = 0.0
        detector = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, name)), parameters)
        corners, ids, _ = detector.detectMarkers(image)
        if ids is not None:
            for quad, ident in zip(corners, ids.flatten()):
                points = quad.reshape(4, 2)
                found.append({'dictionary': name, 'id': int(ident), 'number': None,
                              'corners': points.tolist(), 'center': points.mean(axis=0).tolist(),
                              'side_px': float(np.linalg.norm(points - np.roll(points, 1, axis=0), axis=1).mean())})
    return found


def gauges(image, *, camera=False):
    """Find printed dials; camera=True expects one upright card with colored upper part."""
    red, green = color_masks(image, camera=camera)
    if camera:
        hue, saturation, value = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
        red, green = red & (saturation > 80), green & (saturation > 80)
        if not red.any() or not green.any():
            return []
        red_y, green_y = np.where(red)[0].mean(), np.where(green)[0].mean()
        if max(red_y, green_y) > image.shape[0]*.55 or abs(red_y-green_y) > image.shape[0]*.22:
            return []
    mask = ((red | green).astype(np.uint8) * 255)
    if not camera:
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if camera:
        parts = []
        for ink in (red, green):
            upper = ink.astype(np.uint8).copy()
            upper[round(len(upper)*.72):] = 0
            pieces, _ = cv2.findContours(upper, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            if not pieces:
                return []
            largest = max(cv2.contourArea(p) for p in pieces)
            parts.extend(p for p in pieces if cv2.contourArea(p) >= max(10, largest*.08))
        contours = [cv2.convexHull(np.concatenate(parts))]
    result = []
    yy, xx = np.indices(mask.shape)
    dark = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) < 85
    if camera:
        # Each ink has its own brightness; dark green fill must not become a black needle.
        base = max(35, .5 * np.percentile(value[red | green], 80))
        red_threshold = max(25, .6 * np.percentile(value[red], 80))
        green_threshold = min(base, max(25, .75 * np.percentile(value[green], 80)))
        dark = value < np.where((hue < 18) | (hue > 150), red_threshold, green_threshold)
        red, green = red & ~dark, green & ~dark
    for contour in contours:
        if cv2.contourArea(contour) < 250:
            continue
        (cx, cy), radius = cv2.minEnclosingCircle(contour)
        if radius < 18:
            continue
        distance = np.hypot(xx - cx, yy - cy)
        disk = distance < radius
        if (np.count_nonzero(red & disk) < .09 * math.pi * radius**2 or
                np.count_nonzero(green & disk) < .09 * math.pi * radius**2):
            continue
        pivots = [('enclosing_circle', cx, cy)]
        if camera:
            # A projected semicircle's enclosing-circle center can sit above the actual pivot.
            box = cv2.boxPoints(cv2.minAreaRect(contour))
            ends = np.roll(box, -1, axis=0)
            widths = np.linalg.norm(ends-box, axis=1)
            mids = (box+ends)/2
            bottom = np.where((widths > widths.max()*.95) & (mids[:,1] > cy))[0]
            if len(bottom):
                j = bottom[np.argmax(mids[bottom,1])]
                if abs(float(ends[j,1]-box[j,1])) < .3*widths[j]:
                    pivots.append(('scale_base', *mids[j].tolist()))
            hull_mask = np.zeros(mask.shape, np.uint8)
            cv2.fillConvexPoly(hull_mask, contour, 1)
            py, px = np.where(dark & (distance < .4*radius) & hull_mask.astype(bool))
            if len(px) >= 10:
                bottom = py.max()
                pivots.append(('pointer_base', float(np.median(px[py >= bottom-.04*radius])), float(bottom)))
        hypotheses = []
        for method, cx, cy in pivots:
            distance = np.hypot(xx-cx, yy-cy)
            disk = distance < radius
            if (np.count_nonzero(red & disk) < .09*math.pi*radius**2 or
                    np.count_nonzero(green & disk) < .09*math.pi*radius**2):
                continue
            candidates = []
            pointer_diagnostics = {}
            if camera:
                candidates = camera_pointer(dark, red, green, cx, cy, radius, diagnostics=pointer_diagnostics)
            else:
                pointer = (dark & (distance < .87 * radius)).astype(np.uint8)
                count, labels, stats, _ = cv2.connectedComponentsWithStats(pointer)
                for label in range(1, count):
                    py, px = np.where(labels == label)
                    if len(px) >= 10 and distance[py, px].min() < .16 * radius:
                        far = distance[py, px] > .45 * radius
                        if np.count_nonzero(far) >= 5:
                            vectors = np.column_stack([px[far] - cx, py[far] - cy])
                            unit = vectors / np.linalg.norm(vectors, axis=1)[:, None]
                            if np.linalg.norm(unit.mean(axis=0)) < .9:
                                continue
                            angle = math.atan2(float(np.mean(py[far]) - cy), float(np.mean(px[far]) - cx))
                            lengths = distance[py, px]
                            candidates.append((angle, float(lengths.max()), len(px)))
            item = {'center': [cx, cy], 'radius_px': radius, 'sector': None, 'state': 'UNKNOWN', 'marker_id': -1,
                    'reason': pointer_diagnostics.get('reason', 'pointer_ambiguous'), 'association': None}
            if len(candidates) == 1:
                if camera:
                    angle, length, area, boundary = candidates[0]
                    item['boundary_arrow_verified'] = boundary
                else:
                    angle, length, area = candidates[0]
                # Probe both sides of the pointer at several radii, never its black body.
                votes = []
                for delta in (-.18, -.11, .11, .18):
                    for fraction in (.65, .78, .91):
                        x = int(round(cx + radius * fraction * math.cos(angle + delta)))
                        y = int(round(cy + radius * fraction * math.sin(angle + delta)))
                        if 0 <= y < image.shape[0] and 0 <= x < image.shape[1]:
                            if camera and dark[y, x]:
                                continue
                            votes.append('red' if red[y, x] else 'green' if green[y, x] else 'white')
                item['pointer_angle_deg'] = math.degrees(angle)
                item['color_votes'] = votes
                item['pointer_length_ratio'] = length / radius
                enough_votes = len(votes) >= 6 if camera else len(votes) == 12
                # Perspective can place outer probes on white paper; require six colored probes and no opposing color.
                required_votes = max(6, math.ceil(.9*(len(votes)-votes.count('white')))) if camera else 10
                if length < .55 * radius:
                    item['reason'] = 'pointer_ambiguous'
                elif camera and boundary:
                    item['reason'] = 'boundary'
                elif 'red' in votes and 'green' in votes:
                    item['reason'] = 'colors_ambiguous' if camera else 'boundary'
                elif enough_votes and votes.count('red') >= required_votes:
                    item.update(sector='red', reason=None)
                elif enough_votes and votes.count('green') >= required_votes:
                    item.update(sector='green', reason=None)
                else:
                    item['reason'] = 'outside_sectors'
            if camera:
                item['center_method'] = method
            hypotheses.append(item)
        if not hypotheses:
            continue
        item = hypotheses[0]
        if camera:
            usable = [g for g in hypotheses if g['sector'] or g['reason'] == 'boundary']
            outcomes = {g['sector'] or g['reason'] for g in usable}
            if item['reason'] == 'pointer_conflict':
                item = dict(item, sector=None, reason='pointer_conflict', boundary_arrow_verified=False)
            elif len(outcomes) == 1:
                item = usable[0]
            elif len(outcomes) > 1:
                item = dict(item, sector=None, reason='geometry_conflict', boundary_arrow_verified=False)
                item['conflicting_outcomes'] = sorted(outcomes)
        result.append(item)
    return sorted(result, key=lambda g: (g['center'][1], g['center'][0]))


def camera_pointer(dark, red, green, cx, cy, radius, *, diagnostics=None):
    """Inside one dial ROI, reject the printed red/green divider using flank colors."""
    angles = np.deg2rad(np.arange(-180, 180))
    radii = np.linspace(.3, .88, 24) * radius
    def sample(mask, offset, distances=radii):
        x = np.rint(cx + np.cos(angles[:, None] + offset) * distances).astype(int)
        y = np.rint(cy + np.sin(angles[:, None] + offset) * distances).astype(int)
        valid = (x >= 0) & (y >= 0) & (x < mask.shape[1]) & (y < mask.shape[0])
        return mask[np.clip(y, 0, mask.shape[0]-1), np.clip(x, 0, mask.shape[1]-1)] & valid
    same_red = sample(red, -.24) & sample(red, .24)
    same_green = sample(green, -.24) & sample(green, .24)
    ray = sample(dark, 0)
    coverage = ray.mean(axis=1)
    flank = radii >= radius*.5
    eligible = (coverage >= .35) & (np.maximum(same_red[:, flank].mean(axis=1), same_green[:, flank].mean(axis=1)) >= .6)
    # A boundary arrow has a wide body/head and a narrow tip; a constant-width divider does not.
    offset = np.arctan2(.055 * radius, radii)
    left_edge, right_edge = sample(dark, -offset), sample(dark, offset)
    wide = left_edge & right_edge
    middle = (radii >= radius*.35) & (radii <= radius*.75)
    tip_radii = np.array([.93, .95, .97])*radius
    tip_offset = np.arctan2(.055*radius, tip_radii)
    boundary = ((coverage >= .65) &
                ((sample(green, -.24) & sample(red, .24))[:, flank].mean(axis=1) >= .6) &
                (wide[:, middle].mean(axis=1) >= .25) &
                (np.maximum(sample(dark, -tip_offset, tip_radii).mean(axis=1),
                            sample(dark, tip_offset, tip_radii).mean(axis=1)) <= .25))
    on_boundary = bool(boundary.any())
    if on_boundary:
        boundary_peak = int(np.argmax(np.where(boundary, coverage, 0)))
        if eligible.any():
            peak = int(np.argmax(np.where(eligible, coverage, 0)))
            separation = abs(np.angle(np.exp(1j*(angles[peak]-angles[boundary_peak]))))
            if separation > np.deg2rad(35):
                if diagnostics is not None:
                    diagnostics['reason'] = 'pointer_conflict'
                return []
        eligible = boundary
    if not eligible.any():
        return []
    peak = int(np.argmax(np.where(eligible, coverage, 0)))
    distance = np.abs(np.angle(np.exp(1j * (angles - angles[peak]))))
    strong = eligible & (coverage >= coverage[peak] * .8)
    if np.any(strong & (distance > np.deg2rad(30))):
        if diagnostics is not None:
            diagnostics['reason'] = 'pointer_conflict'
        return []
    direction = np.angle(np.sum(coverage[strong] * np.exp(1j * angles[strong])))
    if not on_boundary and np.count_nonzero(strong) < 2:
        return []  # One isolated angular sample is not a resolved needle.
    if direction >= 0:
        return []  # Upright camera profile has colored sectors only above the pivot.
    length = radii[ray[peak]].max()
    return [(float(direction), float(length), int(coverage[peak] * len(radii)), on_boundary)]


def associate(dials, detected):
    """Conservative mutual nearest pairing inside the supplied single-asset image."""
    if not dials or not detected:
        return
    costs = np.full((len(dials), len(detected)), np.inf)
    for i, gauge in enumerate(dials):
        for j, marker in enumerate(detected):
            diameter = 2 * gauge['radius_px']
            scale = marker['side_px'] / diameter
            distance = np.linalg.norm(np.array(gauge['center']) - marker['center']) / diameter
            if .5 < scale < 1.7 and .6 < distance < 2.7:
                costs[i, j] = distance
    for i, gauge in enumerate(dials):
        j = int(np.argmin(costs[i]))
        if not np.isfinite(costs[i, j]) or np.argmin(costs[:, j]) != i:
            continue
        row = np.sort(costs[i])
        col = np.sort(costs[:, j])
        if ((len(row) > 1 and row[1] - row[0] < .35) or
                (len(col) > 1 and col[1] - col[0] < .35)):
            continue
        gauge['association'] = {'marker_index': j, 'dictionary': detected[j]['dictionary'],
                                'id': detected[j]['id'], 'number': None}


def ordered_quad(points):
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    # Centroid angle sorting also handles diamond-shaped plates without duplicate corners.
    angles = np.arctan2(points[:, 1] - points[:, 1].mean(), points[:, 0] - points[:, 0].mean())
    points = points[np.argsort(angles)]
    return np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)


def plate_rois(image, *, camera=False):
    red, _ = color_masks(image, camera=camera)
    contours, hierarchy = cv2.findContours(red.astype(np.uint8), cv2.RETR_CCOMP if camera else cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    groups = [(contours, .09)]
    if camera and hierarchy is not None:
        # The white hole stays rectangular even when a valve touches the outside of the red frame.
        holes = [c for c, h in zip(contours, hierarchy[0]) if h[3] >= 0]
        outer = [c for c, h in zip(contours, hierarchy[0]) if h[3] < 0]
        groups = [(holes, .03), ([cv2.convexHull(np.concatenate(outer))], .09)]
    for group, margin_fraction in groups:
        rois = []
        for contour in group:
            area = cv2.contourArea(contour)
            if area < 300:
                continue
            approx = cv2.approxPolyDP(contour, .03 * cv2.arcLength(contour, True), True)
            if camera and len(approx) != 4:
                rect = cv2.minAreaRect(contour)
                if rect[1][0] * rect[1][1] > 0 and area / (rect[1][0] * rect[1][1]) > .75:
                    approx = cv2.boxPoints(rect).reshape(4, 1, 2)
            if len(approx) != 4 or not cv2.isContourConvex(approx):
                continue
            quad = ordered_quad(approx)
            if camera:
                before, after = quad-np.roll(quad, 1, axis=0), np.roll(quad, -1, axis=0)-quad
                skew = np.abs(np.sum(before*after, axis=1) / np.linalg.norm(before, axis=1) / np.linalg.norm(after, axis=1))
                # A broken frame can turn its white hole into a trapezoid that clips the letter.
                if skew.max() > .5:
                    quad = ordered_quad(cv2.boxPoints(cv2.minAreaRect(contour)))
            w = int(max(np.linalg.norm(quad[1] - quad[0]), np.linalg.norm(quad[2] - quad[3])))
            h = int(max(np.linalg.norm(quad[3] - quad[0]), np.linalg.norm(quad[2] - quad[1])))
            if min(w, h) < 20 or not .4 < w / h < 5:
                continue
            transform = cv2.getPerspectiveTransform(quad, np.float32([[0, 0], [w-1, 0], [w-1, h-1], [0, h-1]]))
            crop = cv2.warpPerspective(image, transform, (w, h))
            margin = max(3, int(min(w, h) * margin_fraction))
            crop = crop[margin:h-margin, margin:w-margin]
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            if np.mean(gray > (80 if camera else 200)) < .35:
                continue
            rois.append((quad.tolist(), crop))
        if rois:
            return rois
    return []


def ocr(image, executable, language, *, psm=7):
    if psm not in (7, 10):
        raise ValueError('Expected line or single-character OCR mode')
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    factor = 96 / gray.shape[0] if psm == 10 else max(1., 160 / gray.shape[0])
    gray = cv2.resize(gray, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
    gray = cv2.copyMakeBorder(gray, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
    ok, png = cv2.imencode('.png', gray)
    if not ok:
        raise ValueError('OCR encoding failed')
    command = [str(executable), 'stdin', 'stdout', '-l', language, '--psm', str(psm)]
    completed = subprocess.run(command + ['tsv'], input=png.tobytes(), capture_output=True,
                               timeout=15, check=True)
    rows = list(csv.DictReader(io.StringIO(completed.stdout.decode('utf-8')), delimiter='\t'))
    words = [r for r in rows if r['text'].strip() and float(r['conf']) >= 0]
    raw = ' '.join(r['text'] for r in words)
    return {'language': language, 'raw': raw, 'normalized': unicodedata.normalize('NFC', raw).strip(),
            'score': min((float(r['conf']) for r in words), default=0)}


def inspect(image, dictionary=None, language=None, tesseract=None, *, fields=None):
    fields = {'marker', 'gauge_sector', 'plate_code'} if fields is None else set(fields)
    if not fields <= {'marker', 'gauge_sector', 'plate_code'}:
        raise ValueError('Unknown inspection field')
    detected = markers(image, dictionary) if fields & {'marker', 'gauge_sector'} else []
    dials = gauges(image) if 'gauge_sector' in fields else []
    if dictionary:
        associate(dials, detected)
    plates = []
    for quad, crop in (plate_rois(image) if 'plate_code' in fields else []):
        alternatives = []
        reason = 'ocr_unavailable'
        if tesseract:
            try:
                alternatives = [ocr(crop, tesseract, lang) for lang in ([language] if language else ['eng', 'rus'])]
                reason = 'alphabet_unconfirmed' if language is None else 'single_frame'
            except (OSError, subprocess.SubprocessError):
                reason = 'ocr_error'
        usable = [a for a in alternatives if a['normalized'] and a['score'] >= 80]
        value = usable[0]['normalized'] if language and len(usable) == 1 else None
        plates.append({'corners': quad, 'code': '', 'candidate_code': value, 'valid': False,
                       'reason': reason if usable or reason in ('ocr_error', 'ocr_unavailable') else 'ocr_no_reliable_text',
                       'alternatives': alternatives})
    return {'schema_version': 'rtk.vision.offline/0.1', 'mode': 'single_frame_candidates',
            'dictionary_confirmed_by_operator': dictionary, 'language_profile': language,
            'markers': detected, 'gauges': dials, 'plates': plates,
            'warnings': ['single_frame_no_temporal_confirmation', 'number_mapping_unconfirmed'] +
                        ([] if dictionary else ['unknown_dictionary']),
            'animal': {'presence': 'UNKNOWN', 'species': '', 'reason': 'out_of_scope'}}


def annotated(image, result):
    out = image.copy()
    drawn = set()
    for marker in result['markers']:
        q = np.array(marker['corners'], np.int32)
        key = tuple(np.round(marker['center']).astype(int))
        if key in drawn:
            continue
        drawn.add(key)
        cv2.polylines(out, [q], True, (180, 0, 180), 2)
        label = f"{marker['dictionary']}:{marker['id']}" if result['dictionary_confirmed_by_operator'] else 'dictionary candidates'
        cv2.putText(out, label, tuple(q[0]),
                    cv2.FONT_HERSHEY_SIMPLEX, .4, (100, 0, 100), 1)
    for i, gauge in enumerate(result['gauges']):
        c = tuple(int(round(x)) for x in gauge['center'])
        cv2.circle(out, c, int(gauge['radius_px']), (255, 100, 0), 2)
        a = gauge['association']
        label = f"g{i}: {gauge['sector'] or gauge['reason']} / ID {a['id'] if a else '?'} CANDIDATE"
        cv2.putText(out, label, (max(0, c[0]-100), c[1]), cv2.FONT_HERSHEY_SIMPLEX, .45, (255, 0, 0), 1)
    for plate in result['plates']:
        cv2.polylines(out, [np.array(plate['corners'], np.int32)], True, (255, 0, 0), 2)
    return out


def judge_text(result, source):
    lines = [f'Источник: {source}; кадр: {result["frame_id"]}',
             'Время кадра: НЕИЗВЕСТНО (статическое изображение)',
             'ОФЛАЙН-МАКЕТ. Только кандидаты одного кадра, подтверждения нет.']
    for marker in result['markers']:
        lines.append(f'Маркер-кандидат: {marker["dictionary"]}, ID {marker["id"]}; порядковый номер НЕ УСТАНОВЛЕН')
    for index, gauge in enumerate(result['gauges']):
        association = gauge['association']
        ident = f'ID {association["id"]}' if association else 'связь с маркером НЕ УСТАНОВЛЕНА'
        value = {'green': 'зелёный', 'red': 'красный'}.get(gauge['sector'], f'НЕ ОПРЕДЕЛЁН ({gauge["reason"]})')
        lines.append(f'Манометр-кандидат {index}: {value}; {ident}; итог UNKNOWN')
    for plate in result['plates']:
        alternatives = '; '.join(f'{a["language"]}: {a["raw"]!r} (OCR score {a["score"]:.1f})' for a in plate['alternatives'])
        lines.append(f'Табличка: НЕ ПОДТВЕРЖДЕНА ({plate["reason"]}); кандидаты: {alternatives or "нет"}')
    lines.append('Животные: вне текущего прототипа')
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('images', nargs='+', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--dictionary', help='Explicit OpenCV dictionary; otherwise scan without pairing')
    parser.add_argument('--language', choices=['eng', 'rus'], help='Explicit synthetic OCR profile')
    parser.add_argument('--tesseract', default=shutil.which('tesseract'))
    args = parser.parse_args()
    # A new output directory protects previous evidence and rejects accidental overwrite.
    args.out.mkdir(parents=True, exist_ok=False)
    logs, records = [], []
    for index, path in enumerate(args.images):
        image = read_image(path)
        result = inspect(image, args.dictionary, args.language, args.tesseract)
        result['frame_id'] = hashlib.sha256(path.read_bytes()).hexdigest()
        result['observed_at'] = None
        result['source_time'] = {'stamp': None, 'domain': 'offline_image', 'semantics': 'unknown'}
        result['method'] = {'name': 'opencv-hsv-pointer-tesseract', 'version': '0.1',
                            'opencv': cv2.__version__, 'numpy': np.__version__,
                            'implementation_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
        name = f'{index:03d}-{path.stem}'
        (args.out / f'{name}.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        write_image(args.out / f'{name}.png', annotated(image, result))
        logs.append(judge_text(result, path.name))
        records.append(json.dumps(result, ensure_ascii=False))
        print(f'{name}: {len(result["markers"])} dictionary matches, {len(result["gauges"])} gauges, {len(result["plates"])} plates')
    (args.out / 'observations.jsonl').write_text('\n'.join(records) + '\n', encoding='utf-8')
    (args.out / 'judge-log.txt').write_text('\n'.join(logs), encoding='utf-8')


if __name__ == '__main__':
    main()
