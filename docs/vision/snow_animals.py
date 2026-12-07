"""Classify a snow figurine crop using local, labelled wolf and deer examples."""

import argparse
from pathlib import Path

import cv2
import numpy as np


FEATURE_SIZE = 97


def animal_features(crop):
    if crop.size == 0 or min(crop.shape[:2]) < 12:
        return None
    aspect = np.clip(np.log(crop.shape[1] / crop.shape[0]), -1.5, 1.5)
    crop = cv2.resize(crop, (48, 48), interpolation=cv2.INTER_AREA)
    hue, saturation, value = cv2.split(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV))
    # Keep dark or saturated pixels so the snow and grey floor contribute less.
    subject = (value < 110) | (saturation > 65)
    if subject.mean() < .05 or value.std() < 12:
        return None
    histograms = []
    for channel, highest in [(hue, 180), (saturation, 256), (value, 256)]:
        counts = np.histogram(channel[subject], bins=8, range=(0, highest))[0]
        histograms.extend(np.sqrt(counts / counts.sum()) / np.sqrt(3))
    grey = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    magnitude, angle = cv2.cartToPolar(cv2.Sobel(grey, cv2.CV_32F, 1, 0),
                                       cv2.Sobel(grey, cv2.CV_32F, 0, 1), angleInDegrees=True)
    shape = []
    for y in range(0, 48, 16):
        for x in range(0, 48, 16):
            cell = np.s_[y:y+16, x:x+16]
            counts, _ = np.histogram(angle[cell] % 180, bins=8, range=(0, 180), weights=magnitude[cell])
            shape.extend(counts / max(1e-6, np.linalg.norm(counts)))
    shape = np.asarray(shape)
    shape = shape / max(1e-6, np.linalg.norm(shape))
    return np.asarray([*histograms, *(shape * .5), aspect * .3], dtype=np.float32)


def read_animal(crop, model):
    feature = animal_features(crop)
    if feature is None:
        return None
    features, labels = model
    distances = np.linalg.norm(features - feature, axis=1)
    scores = sorted((float(np.sort(distances[labels == species])[:2].mean()), species)
                    for species in ('deer', 'wolf'))
    (best, species), (next_best, _) = scores
    if best > .85 or next_best - best < .04:
        return None
    return dict(species=species, distance=round(best, 3), margin=round(next_best-best, 3))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('crops', type=Path, help='Directory with wolf/ and deer/ JPG crops')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    features, labels = [], []
    for species in ('deer', 'wolf'):
        valid = 0
        for path in sorted((args.crops / species).glob('*.jpg')):
            crop = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            if crop is None or (feature := animal_features(crop)) is None:
                continue
            features.extend((feature, animal_features(cv2.flip(crop, 1))))
            labels.extend((species, species))
            valid += 1
        if valid < 2:
            parser.error(f'Expected at least two usable crops for {species}')
    with args.out.open('xb') as output:
        np.savez_compressed(output, features=np.stack(features), labels=np.asarray(labels))
