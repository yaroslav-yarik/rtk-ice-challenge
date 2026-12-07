"""Train YOLO11n on reviewed snow footage and compatible archive annotations."""

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import shutil


ARCHIVE_CLASSES = ['gauge', 'nameplate', 'aruco', 'deer', 'bear']
SNOW_CLASSES = ['gauge', 'nameplate', 'aruco', 'valve', 'assembly', 'animal']


def build_dataset(archive, snow, output):
    archive_config = json.loads((archive / 'data.yaml').read_text(encoding='utf-8'))
    if archive_config['names'] != ARCHIVE_CLASSES:
        raise ValueError('Unexpected label IDs in the archive')
    names = SNOW_CLASSES if snow else SNOW_CLASSES[:3]
    output.mkdir()
    hashes = {}
    counts = {}
    for split in ('train', 'val'):
        images = output / split / 'images'
        labels = output / split / 'labels'
        images.mkdir(parents=True)
        labels.mkdir()
        counts[split] = {}
        for prefix, root in [('archive', archive), ('snow', snow)]:
            if root is None:
                continue
            sample_count, class_counts = 0, Counter()
            source = root / split
            for image in sorted((source / 'images').glob('*.jpg')):
                label = source / 'labels' / image.with_suffix('.txt').name
                if not label.is_file():
                    raise ValueError(f'Missing reviewed annotation for {image}')
                rows = [line.split() for line in label.read_text(encoding='utf-8').splitlines() if line.strip()]
                ids = [int(row[0]) for row in rows]
                if prefix == 'archive':
                    if any(not 0 <= i < len(ARCHIVE_CLASSES) for i in ids):
                        raise ValueError(f'Unexpected archive class ID in {label}')
                    if not ids or any(i in (3, 4) for i in ids):
                        continue
                for row, class_id in zip(rows, ids):
                    x, y, w, h = map(float, row[1:])
                    if (not 0 <= class_id < len(names) or not all(map(math.isfinite, (x, y, w, h)))
                            or min(w, h) <= 0 or x-w/2 < -1e-5 or y-h/2 < -1e-5
                            or x+w/2 > 1+1e-5 or y+h/2 > 1+1e-5):
                        raise ValueError(f'Invalid bounding box in {label}')
                digest = hashlib.sha256(image.read_bytes()).digest()
                if hashes.setdefault(digest, split) != split:
                    raise ValueError(f'Image appears in both splits: {image}')
                shutil.copyfile(image, images / f'{prefix}-{image.name}')
                shutil.copyfile(label, labels / f'{prefix}-{label.name}')
                sample_count += 1
                class_counts.update(names[i] for i in ids)
            if not sample_count:
                raise ValueError(f'No reviewed images in {source}')
            counts[split][prefix] = dict(images=sample_count, boxes=dict(class_counts))
        if snow and not set(names[3:]).issubset(counts[split]['snow']['boxes']):
            raise ValueError(f'Snow split {split} must include all new object categories')
    data = output / 'data.yaml'
    data.write_text(json.dumps(dict(path=output.as_posix(), train='train/images',
                                    val='val/images', names=names)) + '\n', encoding='utf-8')
    (output / 'source-counts.json').write_text(json.dumps(counts, indent=2) + '\n', encoding='utf-8')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--snow', type=Path)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--epochs', type=int, default=20)
    parser.add_argument('--device', default='0')
    args = parser.parse_args()
    output = args.out.resolve()
    model = args.model.resolve(strict=True)
    if not model.is_file() or args.epochs < 1:
        parser.error('Expected an existing weights file and a positive number of epochs')
    output.mkdir(parents=True, exist_ok=False)
    data = build_dataset(args.archive, args.snow, output / 'dataset')
    os.environ.update(YOLO_CONFIG_DIR=str(output / 'ultralytics'), MPLCONFIGDIR=str(output / 'matplotlib'),
                      YOLO_OFFLINE='true', YOLO_AUTOINSTALL='False', WANDB_MODE='disabled')
    os.chdir(output)
    from ultralytics import YOLO, settings
    settings.update(dict.fromkeys(('sync', 'wandb', 'mlflow', 'comet', 'clearml', 'dvc', 'tensorboard', 'raytune'), False))
    YOLO(str(model)).train(data=str(data), project=str(output), name='training',
                           epochs=args.epochs, imgsz=480, batch=6, workers=0, device=args.device,
                           amp=False, plots=False, mosaic=0, fliplr=0, seed=42)


if __name__ == '__main__':
    main()
