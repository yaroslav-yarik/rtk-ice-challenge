"""CPU ONNX preview of YOLO detect/OBB models. No robot control."""
import ast
import math
import cv2
import numpy as np

# shortcut: limits fitted to this recording's camera distance; recalibrate for closer approaches.
MAX_OBJECT_SPAN_FRACTIONS = dict(gauge=.15, nameplate=.15, aruco=118/720, deer=.225, bear=.225)


def filter_object_size(found, shape, rejected=None):
    """Measure in original-frame pixels, before clipping or any crop magnification."""
    kept = []
    for item in found:
        limit = min(shape[:2]) * MAX_OBJECT_SPAN_FRACTIONS.get(item['name'], .15)
        spans = np.ptp(item['corners'], axis=0)
        limits = np.array([limit, limit * (1.5 if item['name'] == 'deer' else 1.)])
        axis = int(np.argmax(spans / limits))
        span, limit = float(spans[axis]), float(limits[axis])
        if span > limit + 1e-5:
            if rejected is not None:
                rejected.append(dict(item, reason='object_too_large', span_px=span, limit_px=limit))
        else:
            kept.append(item)
    return kept


def letterbox(image, size):
    height, width = image.shape[:2]
    scale = min(size / width, size / height)
    resized = cv2.resize(image, (round(width * scale), round(height * scale)))
    left, top = (size - resized.shape[1]) // 2, (size - resized.shape[0]) // 2
    canvas = np.full((size, size, 3), 114, np.uint8)
    canvas[top:top + resized.shape[0], left:left + resized.shape[1]] = resized
    tensor = np.ascontiguousarray(canvas[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255
    return tensor, scale, left, top


def detections(output, names, scale, left, top, confidence=.35, task='obb', aruco_confidence=.75):
    # shortcut: static YOLO detect/OBB exports without NMS; other heads need fixtures.
    rows = np.asarray(output)
    if task not in ('detect', 'obb'):
        raise ValueError('Unsupported model task')
    if rows.ndim != 3 or rows.shape[0] != 1 or rows.shape[1] != 4 + len(names) + (task == 'obb'):
        raise ValueError('Unexpected YOLO output shape for model task')
    rows = rows[0].T
    if not np.isfinite(rows).all():
        raise ValueError('Non-finite model output')
    classes = rows[:, 4:4 + len(names)].argmax(axis=1)
    scores = rows[np.arange(len(rows)), 4 + classes]
    thresholds = np.array([max(confidence, aruco_confidence) if names[i] == 'aruco' else confidence for i in range(len(names))])
    chosen = np.flatnonzero((scores >= thresholds[classes]) & (rows[:, 2] > 0) & (rows[:, 3] > 0))
    chosen = chosen[np.argsort(scores[chosen])[::-1]][:300]
    found = []
    for category in sorted(set(classes[chosen])):
        indices = [int(i) for i in chosen if classes[i] == category]
        boxes = [((float(rows[i, 0]), float(rows[i, 1])),
                  (float(rows[i, 2]), float(rows[i, 3])), math.degrees(float(rows[i, -1])) if task == 'obb' else 0.) for i in indices]
        if task == 'obb':
            kept = cv2.dnn.NMSBoxesRotated(boxes, [float(scores[i]) for i in indices], confidence, .45)
        else:
            xywh = [[cx-w/2, cy-h/2, w, h] for (cx, cy), (w, h), _ in boxes]
            kept = cv2.dnn.NMSBoxes(xywh, [float(scores[i]) for i in indices], confidence, .5)
        for k in np.asarray(kept).reshape(-1):
            i = indices[int(k)]
            corners = (cv2.boxPoints(boxes[int(k)]) - (left, top)) / scale
            found.append(dict(class_id=int(category), name=names[int(category)],
                              confidence=float(scores[i]), corners=corners))
    return sorted(found, key=lambda item: item['confidence'], reverse=True)[:50]


def animal_overlap(first, second):
    low,high = first['corners'].min(axis=0),first['corners'].max(axis=0)
    other_low,other_high = second['corners'].min(axis=0),second['corners'].max(axis=0)
    area,other_area = float(np.prod(high-low)),float(np.prod(other_high-other_low))
    overlap = float(np.prod(np.maximum(0,np.minimum(high,other_high)-np.maximum(low,other_low))))
    return overlap/max(1e-9,area+other_area-overlap),overlap/max(1e-9,min(area,other_area))


class Detector:
    def __init__(self, path, *, refine_animals=False):
        self.refine_animals = refine_animals
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])
        meta = self.session.get_modelmeta().custom_metadata_map
        self.task = meta.get('task')
        if self.task not in ('detect', 'obb'):
            raise ValueError('Only detect and OBB models are supported')
        names = ast.literal_eval(meta['names'])
        if not isinstance(names, dict) or sorted(names) != list(range(len(names))) or not 1 <= len(names) <= 100:
            raise ValueError('Invalid class map')
        if not all(isinstance(x, str) and 1 <= len(x) <= 80 for x in names.values()):
            raise ValueError('Invalid class name')
        self.names = names
        inputs = self.session.get_inputs()
        if len(inputs) != 1 or inputs[0].shape[:2] != [1, 3] or inputs[0].shape[2] != inputs[0].shape[3]:
            raise ValueError('Static square RGB input required')
        self.input = inputs[0].name
        self.size = inputs[0].shape[2]
        if not isinstance(self.size, int) or not 160 <= self.size <= 640:
            raise ValueError('Input size outside preview limit')

    def _predict(self, image, confidence=.35, aruco_confidence=.75):
        tensor, scale, left, top = letterbox(image, self.size)
        output = self.session.run(None, {self.input: tensor})[0]
        return detections(output, self.names, scale, left, top, task=self.task, confidence=confidence,
                          aruco_confidence=aruco_confidence)

    def predict_snow(self, image):
        # Snow readers validate weak dials and handle assemblies of any span.
        return self._predict(image, confidence=.045, aruco_confidence=.25)

    def predict(self, image, *, rejected=None):
        if not self.refine_animals or self.task != 'detect' or set(self.names.values()) != {'gauge','nameplate','aruco','deer','bear'}:
            return filter_object_size(self._predict(image), image.shape, rejected)
        raw = self._predict(image, confidence=.05)
        found = filter_object_size([d for d in raw if d['confidence'] >= (.75 if d['name']=='aruco' else .35)],
                                   image.shape, rejected)
        raw = filter_object_size(raw, image.shape)
        plates = [d for d in found if d['name']=='nameplate' and d['confidence']>=.7]
        plate = max(plates,key=lambda d:np.prod(np.ptp(d['corners'],axis=0))) if plates else None
        if plate is not None:
            low,high = plate['corners'].min(axis=0),plate['corners'].max(axis=0)
            cell_span = float(max(high-low))
            cell_x,cell_y = float((low[0]+high[0])/2),float(high[1])
        # shortcut: upright floor cell near the largest plate; calibrate before live use.
        def relevant(item):
            low,high = item['corners'].min(axis=0),item['corners'].max(axis=0)
            cx,cy = (low+high)/2
            span = float(max(high-low))
            if not 16 <= span < .35*max(image.shape[:2]):
                return False
            if plate is not None:
                return abs(cx-cell_x)<3*cell_span and cell_y-.35*cell_span<cy<cell_y+4*cell_span
            return cy>image.shape[0]*.5 and item['confidence']>=.35
        proposals = [d for d in raw if d['name'] in ('deer','bear') and relevant(d)]
        animals = [d for d in found if d['name'] in ('deer','bear') and relevant(d)]
        others = [d for d in found if d['name'] not in ('deer','bear')]
        if not proposals:
            return others+animals
        proposal = max(proposals,key=lambda d:d['confidence'])
        low,high = proposal['corners'].min(axis=0),proposal['corners'].max(axis=0)
        cx,cy = (low+high)/2
        span = float(max(high-low))
        a,b = np.maximum([0,0],np.rint([cx-1.25*span,cy-1.25*span])).astype(int)
        c,d = np.minimum([image.shape[1],image.shape[0]],np.rint([cx+1.25*span,cy+1.25*span])).astype(int)
        if min(c-a,d-b)<64 or (c-a)*(d-b)>image.shape[0]*image.shape[1]*.6:
            return others+animals
        refined = filter_object_size(
            [dict(item,corners=item['corners']+[a,b]) for item in self._predict(image[b:d,a:c])
             if item['name'] in ('deer','bear')], image.shape, rejected)
        animals = sorted(animals+refined,
                         key=lambda item:-item['confidence'])
        ambiguous = set()
        for i,item in enumerate(animals):
            for other in animals+[proposal]:
                if item['name'] == other['name']:
                    continue
                iou,containment = animal_overlap(item,other)
                # Scores from different scales are not calibrated votes for species.
                if iou > .25 or containment > .5:
                    ambiguous.add(i)
        kept = []
        for i,item in enumerate(animals):
            if i in ambiguous:
                continue
            duplicate = False
            for other in kept:
                iou,containment = animal_overlap(item,other)
                if iou > .45 or containment > .8:
                    duplicate = True
                    break
            if not duplicate:
                kept.append(item)
        return sorted(others+kept,
                      key=lambda item:-item['confidence'])[:50]


def annotate(image, found, elapsed_ms, *, rejected=()):
    canvas = image.copy()
    for index, item in enumerate(found):
        points = np.rint(item['corners']).astype(np.int32)
        color = (60, 230, 80)
        cv2.polylines(canvas, [points], True, color, 2)
        x, y = points.min(axis=0)
        label = f"#{index+1} {item['name']} {item['confidence']:.0%}"
        cv2.putText(canvas, label, (max(0, int(x)), max(35, int(y) - 5)), cv2.FONT_HERSHEY_SIMPLEX, .6, color, 2)
    for index, item in enumerate(rejected):
        points = np.clip(np.rint(item['corners']), [0,0], [canvas.shape[1]-1,canvas.shape[0]-1]).astype(np.int32)
        cv2.polylines(canvas, [points], True, (40,40,240), 2)
        x, y = points.min(axis=0)
        label = f"SKIP R{index+1} {item['name']} too_large {item['span_px']:.0f}>{item['limit_px']:.0f}px"
        text_width = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, .5, 2)[0][0]
        anchor = (max(0,min(int(x),canvas.shape[1]-text_width-5)), max(52,min(int(y)-5,canvas.shape[0]-5)))
        cv2.putText(canvas, label, anchor, cv2.FONT_HERSHEY_SIMPLEX, .5, (40,40,240), 2)
    cv2.putText(canvas, f'PREVIEW | {len(found)} objects | SKIP too_large: {len(rejected)} | inference {elapsed_ms:.0f} ms',
                (12, 25), cv2.FONT_HERSHEY_SIMPLEX, .65, (0, 240, 255), 2)
    return canvas
