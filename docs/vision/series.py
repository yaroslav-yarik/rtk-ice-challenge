"""Local replay and conservative temporal confirmation for one externally identified subject."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re


MIN_FRAMES = 3
MIN_SPAN_MS = 200
WINDOW_MS = 2000


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def validate_value(field, value):
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValueError('Observation value must be an object or null')
    if field == 'plate_code':
        if set(value) != {'code', 'language'} or value['language'] not in ('eng', 'rus'):
            raise ValueError('Plate requires code and explicit language')
        if not isinstance(value['code'], str) or not value['code'].strip() or len(value['code']) > 128:
            raise ValueError('Invalid plate code')
    else:
        expected = {'dictionary', 'id', 'sector'} if field == 'gauge_sector' else {'dictionary', 'id'}
        if set(value) != expected or not isinstance(value['dictionary'], str) or not re.fullmatch(r'DICT_[A-Za-z0-9_]+', value['dictionary']):
            raise ValueError('Marker requires dictionary and raw ID')
        if type(value['id']) is not int or value['id'] < 0:
            raise ValueError('Invalid raw marker ID')
        if field == 'gauge_sector' and value['sector'] not in ('red', 'green'):
            raise ValueError('Invalid gauge sector')


class Confirmation:
    """One run/inspection/asset/subject/field/profile per instance; no tracking or shared history."""
    def __init__(self, context, field, profile_sha256):
        if set(context) != {'run_id', 'inspection_id', 'asset_id', 'subject_id'}:
            raise ValueError('Explicit run, inspection, asset and subject identifiers required')
        if any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', v) for v in context.values()):
            raise ValueError('Invalid context identifier')
        if field not in ('marker', 'plate_code', 'gauge_sector'):
            raise ValueError('Unsupported field')
        if not isinstance(profile_sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', profile_sha256):
            raise ValueError('Profile SHA256 required')
        self.context, self.field, self.profile = dict(context), field, profile_sha256
        self.seen = {}
        self.pending = []
        self.last_ms = None
        self.identity = None
        self.locked_conflict = False
        self.last_confirmed = None
        self.status, self.reason = 'unknown', 'no_observations'
        self.seq = 0
        self.ended_ms = None

    def snapshot(self):
        support = None
        if self.status == 'confirmed':
            support = {'frame_ids': [p['frame_id'] for p in self.pending],
                       'first_elapsed_ms': self.pending[0]['elapsed_ms'],
                       'last_elapsed_ms': self.pending[-1]['elapsed_ms'],
                       'span_ms': self.pending[-1]['elapsed_ms'] - self.pending[0]['elapsed_ms']}
        return deepcopy({'status': self.status, 'reason': self.reason,
                         'value': self.last_confirmed['value'] if self.status == 'confirmed' else None,
                         'support': support, 'last_confirmed': self.last_confirmed})

    def _supported(self):
        return (len(self.pending) >= MIN_FRAMES and
                self.pending[-1]['elapsed_ms'] - self.pending[0]['elapsed_ms'] >= MIN_SPAN_MS)

    def _expire(self, elapsed_ms):
        self.pending = [p for p in self.pending if elapsed_ms - p['elapsed_ms'] <= WINDOW_MS]
        if self.status == 'confirmed' and not self._supported():
            self.status, self.reason = 'unknown', 'expired_evidence'
        elif self.status == 'candidate' and not self.pending:
            self.status, self.reason = 'unknown', 'expired_evidence'

    def finish(self, elapsed_ms):
        if type(elapsed_ms) is not int or elapsed_ms < 0 or (self.last_ms is not None and elapsed_ms < self.last_ms):
            raise ValueError('Inspection end must not precede its observations')
        if self.ended_ms is not None and elapsed_ms != self.ended_ms:
            raise ValueError('Inspection already ended at another timestamp')
        self._expire(elapsed_ms)
        self.ended_ms = elapsed_ms
        return self.snapshot()

    def update(self, frame_id, elapsed_ms, value, reason=None):
        if self.ended_ms is not None:
            raise ValueError('Inspection ended; start a new inspection')
        validate_value(self.field, value)
        if not isinstance(frame_id, str) or not re.fullmatch(r'[a-f0-9]{64}', frame_id):
            raise ValueError('Decoded-pixel SHA256 required as frame_id')
        if type(elapsed_ms) is not int or elapsed_ms < 0:
            raise ValueError('Non-negative integer elapsed_ms required')
        if reason is not None and (not isinstance(reason, str) or len(reason) > 128):
            raise ValueError('Invalid reason')
        encoded = canonical(value)
        if self.last_ms is not None and elapsed_ms < self.last_ms:
            raise ValueError('Time must not go backwards; use a new inspection after clock reset')
        if frame_id in self.seen:
            if self.seen[frame_id] != encoded:
                raise ValueError('Same frame/profile has conflicting observation data')
            self.last_ms = elapsed_ms
            self._expire(elapsed_ms)
            return {'event_type': 'ignored', 'reason': 'duplicate_frame', 'frame_id': frame_id,
                    'elapsed_ms': elapsed_ms, 'current': self.snapshot()}
        if self.last_ms is not None and elapsed_ms <= self.last_ms:
            raise ValueError('Time must increase; use a new inspection after clock reset')
        if len(self.seen) >= 10000:
            raise ValueError('Inspection limit: 10000 distinct frames')
        self.seq += 1
        self.last_ms = elapsed_ms
        self.seen[frame_id] = encoded
        value = deepcopy(value)
        event = {'schema_version': 'rtk.vision.series/0.1', **self.context,
                 'field': self.field, 'profile_sha256': self.profile, 'seq': self.seq,
                 'event_id': hashlib.sha256(canonical([self.context, self.field, self.profile, self.seq]).encode('utf-8')).hexdigest(),
                 'event_type': 'observation', 'elapsed_ms': elapsed_ms, 'frame_id': frame_id,
                 'observed_value': value, 'supersedes': None}
        self._expire(elapsed_ms)
        if self.locked_conflict:
            self.status, self.reason = 'conflict', 'identity_conflict_requires_new_inspection'
        elif value is None:
            self.pending.clear()
            self.status, self.reason = 'unknown', reason or 'unreliable_observation'
        else:
            identity = canonical({k: v for k, v in value.items() if k != 'sector'})
            if self.identity is not None and identity != self.identity:
                self.locked_conflict = True
                self.pending.clear()
                self.status, self.reason = 'conflict', 'identity_conflict_requires_new_inspection'
            else:
                self.identity = identity
                changed = bool(self.pending and canonical(self.pending[-1]['value']) != encoded)
                if changed:
                    self.pending.clear()
                self.pending.append({'frame_id': frame_id, 'elapsed_ms': elapsed_ms, 'value': value})
                span = elapsed_ms - self.pending[0]['elapsed_ms']
                supported = self._supported()
                was_confirmed = self.status == 'confirmed'
                self.status = 'confirmed' if supported else 'conflict' if changed else 'candidate'
                self.reason = None if supported else 'contradictory_sector' if changed else 'insufficient_fresh_evidence'
                if supported and not was_confirmed:
                    event['event_type'] = 'revision' if self.last_confirmed else 'decision'
                    event['supersedes'] = self.last_confirmed['event_id'] if self.last_confirmed else None
                    self.last_confirmed = {'event_id': event['event_id'], 'value': value, 'elapsed_ms': elapsed_ms,
                                           'frame_ids': [p['frame_id'] for p in self.pending], 'span_ms': span}
        event.update(status=self.status, reason=self.reason,
                     value=value if self.status == 'confirmed' else None,
                     support={'frame_ids': [p['frame_id'] for p in self.pending],
                              'span_ms': self.pending[-1]['elapsed_ms'] - self.pending[0]['elapsed_ms'] if self.pending else 0},
                     current=self.snapshot())
        return deepcopy(event)


def field_observation(result, field):
    """Select only an unambiguous single subject from offline.inspect; never pick the first of many."""
    if field == 'marker':
        if not result['dictionary_confirmed_by_operator'] or len(result['markers']) != 1:
            return None, 'marker_or_dictionary_ambiguous'
        marker = result['markers'][0]
        return {'dictionary': marker['dictionary'], 'id': marker['id']}, None
    if field == 'plate_code':
        if len(result['plates']) != 1 or not result['language_profile']:
            return None, 'plate_or_alphabet_ambiguous'
        plate = result['plates'][0]
        if not plate['candidate_code']:
            return None, plate['reason']
        return {'code': plate['candidate_code'], 'language': result['language_profile']}, None
    if len(result['gauges']) != 1:
        return None, 'gauge_subject_ambiguous'
    gauge = result['gauges'][0]
    if not gauge['association'] or not gauge['sector']:
        return None, gauge['reason'] or 'ambiguous_association'
    return {'dictionary': gauge['association']['dictionary'], 'id': gauge['association']['id'],
            'sector': gauge['sector']}, None


def readable(value):
    if value is None:
        return 'НЕ ОПРЕДЕЛЕНО'
    if 'code' in value:
        return f'Табличка: {value["code"]!r}; профиль: {value["language"]}'
    marker = f'ID {value["id"]}, {value["dictionary"]}; порядковый номер не утверждён'
    if 'sector' in value:
        return marker + '; сектор: ' + {'red': 'красный', 'green': 'зелёный'}[value['sector']]
    return marker


def replay(manifest_path, out, tesseract=None):
    from offline import inspect, read_image, cv2, np
    manifest_path, out = Path(manifest_path), Path(out)
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest.get('schema_version') != 'rtk.vision.sequence-input/0.1' or type(manifest.get('synthetic')) is not bool:
        raise ValueError('Explicit sequence schema and synthetic flag required')
    frames = manifest['frames']
    if not isinstance(frames, list) or not 1 <= len(frames) <= 10000:
        raise ValueError('Expected 1..10000 frames')
    context = {k: manifest[k] for k in ('run_id', 'inspection_id', 'asset_id', 'subject_id')}
    field = manifest['field']
    profile = {'dictionary': manifest.get('dictionary'), 'language': manifest.get('language'),
               'opencv': cv2.__version__, 'numpy': np.__version__,
               'detector_sha256': hashlib.sha256(Path(inspect.__code__.co_filename).read_bytes()).hexdigest(),
               'series_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               'min_frames': MIN_FRAMES, 'min_span_ms': MIN_SPAN_MS, 'window_ms': WINDOW_MS}
    session = Confirmation(context, field, hashlib.sha256(canonical(profile).encode('utf-8')).hexdigest())
    out.mkdir(parents=True, exist_ok=False)
    root = manifest_path.parent.resolve()
    log = ['ОФЛАЙН-СЕРИЯ. Синтетические данные.' if manifest['synthetic'] else 'ОФЛАЙН-СЕРИЯ. Время только от начала записи.',
           f'Осмотр: {context["inspection_id"]}; объект: {context["subject_id"]}; поле: {field}',
           'Это временное подтверждение локального профиля, не официальная проверка и не ROS-результат.']
    # Stream completed lines, so a later bad input does not discard the valid prefix.
    with (out / 'events.jsonl').open('x', encoding='utf-8') as stream:
        for frame in frames:
            path = (root / frame['image']).resolve()
            if not path.is_relative_to(root):
                raise ValueError('Sequence image must stay inside the dataset directory')
            image = read_image(path)
            frame_id = hashlib.sha256(canonical(list(image.shape)).encode('ascii') + image.tobytes()).hexdigest()
            result = inspect(image, profile['dictionary'], profile['language'], tesseract)
            value, reason = field_observation(result, field)
            event = session.update(frame_id, frame['elapsed_ms'], value, reason)
            event.update(synthetic=manifest['synthetic'], evidence_image=frame['image'])
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            stream.flush()
            state = {'confirmed': 'ПОДТВЕРЖДЕНО ПО СЕРИИ', 'candidate': 'КАНДИДАТ',
                     'unknown': 'НЕ ОПРЕДЕЛЕНО', 'conflict': 'ПРОТИВОРЕЧИЕ', 'ignored': 'ПОВТОР ПРОПУЩЕН'}[event.get('status', 'ignored')]
            log.append(f"От начала: {frame['elapsed_ms']} мс; {event['event_type']}; "
                       f"{state}; {readable(event.get('value'))}; "
                       f"причина: {event.get('reason') or '-'}; исправляет: {event.get('supersedes') or '-'}")
    end_ms = manifest.get('end_elapsed_ms', frames[-1]['elapsed_ms'])
    summary = {'schema_version': 'rtk.vision.series/0.1', **context, 'field': field,
               'synthetic': manifest['synthetic'], 'profile': profile, 'end_elapsed_ms': end_ms,
               'result': session.finish(end_ms)}
    log.append(f'Конец осмотра: {end_ms} мс; текущий статус: {summary["result"]["status"]}; '
               f'{readable(summary["result"]["value"])}; причина: {summary["result"]["reason"] or "-"}')
    support = summary['result']['support']
    if support:
        log.append(f'Текущие доказательства: {support["first_elapsed_ms"]}–{support["last_elapsed_ms"]} мс; '
                   f'разных кадров: {len(support["frame_ids"])}')
    previous = summary['result']['last_confirmed']
    if previous:
        log.append(f'Последнее подтверждение в истории: {previous["elapsed_ms"]} мс; '
                   f'{readable(previous["value"])}; событие: {previous["event_id"]}')
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    (out / 'judge-log.txt').write_text('\n'.join(log) + '\n', encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--tesseract', help='Same local Tesseract executable as offline.py')
    args = parser.parse_args()
    print(json.dumps(replay(args.manifest, args.out, args.tesseract)['result'], ensure_ascii=False))


if __name__ == '__main__':
    main()
