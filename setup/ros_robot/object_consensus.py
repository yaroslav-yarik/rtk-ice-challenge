"""One bounded majority result per continuously visible reader object; no pixels or ML."""
from collections import Counter, deque
from copy import deepcopy
import json
import math


def overlap(a, b):
    area = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - area
    return area/union if union > 0 else 0


class ObjectConsensus:
    def __init__(self):
        self.tracks = []
        self.next_id = 1
        self.context = None
        self.last_time = -math.inf

    def _finish(self, track, reason, now):
        counts = Counter(value for _, value in track['votes'] if value is not None)
        winner, votes = counts.most_common(1)[0] if counts else (None, 0)
        samples = len(track['votes'])
        accepted = (track['evidence_last']-track['first'] >= 2 and votes >= 3 and votes >= .75*samples)
        track['result'] = dict(object_id=track['id'], name=track['name'], status='final',
            value=json.loads(winner) if accepted else None, reason='majority' if accepted else reason,
            votes=votes, samples=samples, elapsed_s=round(now-track['first'], 3))
        track['votes'].clear()
        return deepcopy(track['result'])

    def preview_at(self, regions, timestamp, provenance):
        """Prepare the next consensus; caller commits it only while the frame is fresh."""
        proposed = deepcopy(self)
        if regions is not None:
            proposed.update(regions, timestamp, epoch=provenance['stream_epoch'])
        return proposed

    def update(self, regions, now, *, epoch=0):
        if not math.isfinite(now) or now < self.last_time:
            raise ValueError('Consensus time must be finite and monotonic')
        readings = regions['readings']
        if len(readings) > 50:
            raise ValueError('Expected at most 50 readings')
        for item in readings:
            box = item['roi_xyxy']
            if (len(box) != 4 or not all(math.isfinite(v) for v in box)
                    or box[2] <= box[0] or box[3] <= box[1]):
                raise ValueError('Expected a finite positive reader ROI')
        context = (epoch, regions['reader_profile_sha256'])
        events = []
        active = []
        for track in self.tracks:
            reason = 'stream_or_profile_changed' if context != self.context else 'object_lost'
            if context != self.context or now-track['last'] > 1.5:
                if track['result'] is None:
                    events.append(self._finish(track, reason, now))
            else:
                active.append(track)
        self.tracks, self.context, self.last_time = active, context, now
        # shortcut: ROI overlap only identifies continuous views; use mission IDs for revisits/crossings.
        matches = [[t for t in active if t['name'] == item['name'] and overlap(t['box'], item['roi_xyxy']) >= .3]
                   for item in readings]
        uses = Counter(t['id'] for options in matches for t in options)
        for index, (item, options) in enumerate(zip(readings, matches)):
            if len(options) > 1 or (options and uses[options[0]['id']] != 1):
                item['object_result'] = dict(status='ambiguous', value=None, reason='ambiguous_tracking')
                continue
            if options:
                track = options[0]
            else:
                if any(other['name'] == item['name'] and overlap(other['roi_xyxy'], item['roi_xyxy']) >= .3
                       for j, other in enumerate(readings) if j != index):
                    item['object_result'] = dict(status='ambiguous', value=None, reason='ambiguous_tracking')
                    continue
                if len(self.tracks) >= 50:
                    item['object_result'] = dict(status='ambiguous', value=None, reason='track_limit')
                    continue
                track = dict(id=self.next_id, name=item['name'], box=None, first=now, last=now, evidence_last=now,
                             votes=deque(maxlen=12), result=None)
                self.next_id += 1
                self.tracks.append(track)
            track['box'], track['last'] = list(item['roi_xyxy']), now
            if track['result'] is None:
                frame_id = regions['frame_id']
                if frame_id not in [key for key, _ in track['votes']]:
                    value = item['value']
                    track['votes'].append((frame_id, json.dumps(value, sort_keys=True) if value is not None else None))
                    track['evidence_last'] = now
                counts = Counter(value for _, value in track['votes'] if value is not None)
                votes = max(counts.values(), default=0)
                if ((track['evidence_last']-track['first'] >= 2 and votes >= 3 and votes >= .75*len(track['votes']))
                        or now-track['first'] >= 5):
                    events.append(self._finish(track, 'no_consensus', now))
            item['object_result'] = deepcopy(track['result']) if track['result'] else dict(
                object_id=track['id'], name=track['name'], status='collecting', value=None)
        regions['object_events'] = events
        return events

    def finish(self, now):
        if not math.isfinite(now) or now < self.last_time:
            raise ValueError('Consensus time must be finite and monotonic')
        events = [self._finish(t, 'end_of_video', now) for t in self.tracks if t['result'] is None]
        self.tracks.clear()
        self.last_time = now
        return events
