"""Read the center of the red valve wheel within a detector box (no robot I/O)."""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np


def read_valve(frame, box):
    """Return the wheel center in full-frame pixels and normalized centering error."""
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = (int(round(value)) for value in box)
    x1, x2 = max(x1, 0), min(x2, width)
    y1, y2 = max(y1, 0), min(y2, height)
    if min(x2 - x1, y2 - y1) < 16:
        return None

    hsv = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 100, 65), (12, 255, 255))
    mask |= cv2.inRange(hsv, (167, 100, 65), (179, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), dtype=np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    candidates = []
    for contour in contours:
        if len(contour) < 12:
            continue
        hull = cv2.convexHull(contour)
        area = cv2.contourArea(hull)
        if area < max(45, mask.size * .06) or len(hull) < 5:
            continue
        (cx, cy), (a, b), _ = cv2.fitEllipse(hull)
        if min(a, b) < 10 or min(a, b) / max(a, b) < .48:
            continue
        ellipse_area = np.pi * a * b / 4
        if not .82 <= area / ellipse_area <= 1.12:
            continue
        left, top, box_width, box_height = cv2.boundingRect(hull)
        if left <= 0 or top <= 0 or left + box_width >= mask.shape[1] or top + box_height >= mask.shape[0]:
            continue
        candidates.append((area, cx + x1, cy + y1, a, b))

    candidates.sort(reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[1][0] >= candidates[0][0] * .6):
        return None
    _, x, y, a, b = candidates[0]
    return dict(center_px=[round(x, 2), round(y, 2)],
                error_xy=[round((2 * x + 1 - width) / width, 5), round((2 * y + 1 - height) / height, 5)],
                diameter_px=[round(min(a, b), 2), round(max(a, b), 2)])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('--box', type=int, nargs=4, required=True, metavar=('X1', 'Y1', 'X2', 'Y2'))
    args = parser.parse_args()
    frame = cv2.imdecode(np.frombuffer(args.image.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        parser.error('Unable to decode the image')
    print(json.dumps(read_valve(frame, args.box)))
