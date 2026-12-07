"""Assemble four inspection cards from existing reader text, without image processing."""
from collections import Counter, deque
import hashlib
import json
import math


def majority(samples):
    counts = Counter(value for _, _, value in samples if value is not None)
    value, count = counts.most_common(1)[0] if counts else (None, 0)
    support = [stamp for _, stamp, candidate in samples if value is not None and candidate == value]
    if count >= 3 and count >= .75*len(samples) and max(support)-min(support) >= 2:
        return value
    return None


def validate_observations(regions, detections, rejected):
    if not isinstance(regions, dict) or not isinstance(regions.get('readings'), list):
        raise ValueError('Expected region readings')
    readings = regions['readings']
    if any(not isinstance(items, list) or len(items)>50 for items in (readings,detections,rejected)):
        raise ValueError('Expected bounded lists of readings/detections')
    for item in detections+rejected:
        if not isinstance(item,dict) or not isinstance(item.get('name'),str):
            raise ValueError('Invalid detection')
    if not isinstance(regions.get('reader_profile_sha256'),str):
        raise ValueError('Reader profile missing')
    for item in readings:
        if not isinstance(item,dict) or not isinstance(item.get('name'),str) or 'value' not in item:
            raise ValueError('Invalid reading')
        value = item['value']
        if value is not None and not isinstance(value,dict):
            raise ValueError('Expected a structured reading value')
        if item['name'] in ('nameplate','aruco') and value:
            roi=item.get('roi_xyxy')
            if (not isinstance(roi,(list,tuple)) or len(roi)!=4
                    or any(type(v) not in (float,int) or not math.isfinite(v) for v in roi)
                    or roi[2]<=roi[0] or roi[3]<=roi[1]):
                raise ValueError('Invalid identity ROI')
            if item['name']=='nameplate' and not all(isinstance(value.get(k),str) for k in ('language','code')):
                raise ValueError('Invalid plate')
            if item['name']=='aruco' and (not isinstance(value.get('dictionary'),str) or type(value.get('id')) is not int):
                raise ValueError('Invalid marker')
        if item['name']=='gauge' and value and not isinstance(value.get('sector'),str):
            raise ValueError('Invalid gauge')
        diagnostics=item.get('diagnostics',{})
        if not isinstance(diagnostics,dict):
            raise ValueError('Invalid diagnostics')
        candidates=diagnostics.get('candidates',[])
        if not isinstance(candidates,list) or not all(isinstance(c,dict) for c in candidates):
            raise ValueError('Invalid candidates')


class InspectionAssembler:
    def __init__(self, saved=()):
        self.cards = [dict(key=tuple(c['key']), fields=dict(c['fields'])) for c in saved]
        if len(self.cards) > 4 or len({c['key'] for c in self.cards}) != len(self.cards):
            raise ValueError('Invalid saved assembly identities')
        self.votes = {}
        self.pending = deque(maxlen=12)
        self.seen = deque(maxlen=256)
        self.active = self.profile = None
        self.last = -math.inf
        self.last_pair = -math.inf
        self.rejected_fifth = 0

    def saved(self):
        return [dict(key=list(c['key']), fields=dict(c['fields'])) for c in self.cards]

    def observe(self, report, now):
        if not math.isfinite(now) or now < self.last:
            raise ValueError('Finite monotonic time required')
        if not isinstance(report, dict):
            raise ValueError('Vision status must be an object')
        if report.get('state') != 'LIVE' or report.get('errors'):
            self.pending.clear()
            self.active = None
            return []
        regions = report.get('regions')
        if not regions:
            return []
        detections = report.get('detections', [])
        rejected = report.get('rejected_detections', [])
        validate_observations(regions, detections, rejected)
        coverage = report.get('animal', {})
        if not isinstance(coverage, dict):
            raise ValueError('Invalid coverage')
        readings = regions['readings']
        frame = regions['frame_id']
        if not isinstance(frame, str) or not 1 <= len(frame) <= 128:
            raise ValueError('Reader frame identity required')
        if frame in self.seen:
            return []
        self.seen.append(frame)
        profile = regions['reader_profile_sha256']
        if profile != self.profile or now-self.last > 3:
            self.pending.clear()
            self.active = None
            self.votes.clear()
        self.profile, self.last = profile, now
        plates = [r for r in readings if r['name'] == 'nameplate' and r['value']]
        markers = [r for r in readings if r['name'] == 'aruco' and r['value']]
        pair = None
        if len(plates) == len(markers) == 1:
            p, m = plates[0], markers[0]
            a, b = p['roi_xyxy'], m['roi_xyxy']
            span = max(a[2]-a[0], a[3]-a[1], b[2]-b[0], b[3]-b[1])
            distance = math.hypot((a[0]+a[2]-b[0]-b[2])/2, (a[1]+a[3]-b[1]-b[3])/2)
            # Same ROI classified twice is not a plate/marker pair.
            intersection = max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
            smaller = min((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1]))
            code, language = p['value']['code'], p['value']['language']
            dictionary, identity = m['value']['dictionary'], m['value']['id']
            if (code in ('А','Б','В') and language == 'rus' and isinstance(dictionary,str)
                    and dictionary.startswith('DICT_') and type(identity) is int and identity >= 0
                    and smaller > 0 and distance <= 4*span and intersection < .3*smaller):
                pair = (language, code, dictionary, identity)
        values = {}
        for field, name in (('plate','nameplate'),('marker','aruco'),('gauge','gauge')):
            candidates = set()
            items = [r for r in readings if r['name'] == name]
            for item in items:
                value = item['value']
                if value:
                    if field == 'plate': candidates.add(value['code'])
                    elif field == 'marker': candidates.add(str(value['id']))
                    elif value['sector'] in ('red','green'):
                        candidates.add({'red':'красный','green':'зелёный'}[value['sector']])
                elif field == 'gauge' and item.get('reason') == 'boundary' and any(
                        d.get('boundary_arrow_verified') for d in item.get('diagnostics',{}).get('candidates',[])):
                    candidates.add('между красным и зелёным')
            if items:
                values[field] = next(iter(candidates)) if len(candidates) == 1 else None
        species = {d['name'] for d in detections if d['name'] in ('deer','bear')}
        checked_absence = (coverage.get('coverage_complete') is True
                           and not any(d['name'] in ('deer','bear') for d in rejected))
        values['animal'] = ('есть, '+{'deer':'олень','bear':'медведь'}[next(iter(species))]
                            if len(species) == 1 else 'нет' if checked_absence and not species else None)
        observation = (frame, now, values)
        if pair:
            if self.pending and self.pending[-1][0] != pair:
                self.pending.clear()
            self.pending.append((pair, observation))
            self.last_pair = now
            if pair != self.active:
                self.active = None
                if len(self.pending) < 3 or now-self.pending[0][1][1] < 1:
                    return []
                if pair not in [c['key'] for c in self.cards]:
                    if len(self.cards) == 4:
                        self.rejected_fifth += 1
                        return []
                    # shortcut: complete plate/marker pairs must be unique; identical pairs need pose/mission IDs.
                    self.cards.append(dict(key=pair, fields={}))
                self.active = pair
                observations = [entry[1] for entry in self.pending]
                self.pending.clear()
            else:
                observations = [observation]
                self.pending.clear()
        else:
            self.pending.clear()
            if self.active is None or now-self.last_pair > 1.5:
                self.active = None
                return []
            if not plates and not markers:return []
            if (len(plates)+len(markers)!=1
                    or (plates and plates[0]['value']['language']!=self.active[0])
                    or (markers and markers[0]['value']['dictionary']!=self.active[2])):
                self.active=None
                return []
            # A contradictory partial identity must never update the preceding assembly.
            if ((values.get('plate') and values['plate'] != self.active[1])
                    or (values.get('marker') and values['marker'] != str(self.active[3]))
                    or len(plates) > 1 or len(markers) > 1):
                self.active = None
                return []
            observations = [observation]
        card = next(c for c in self.cards if c['key'] == self.active)
        previous = dict(card['fields'])
        card['fields'].update(plate=self.active[1], marker=str(self.active[3]))
        for frame, stamp, fields in observations:
            for field in ('gauge','animal'):
                if field not in fields:
                    continue
                samples = self.votes.setdefault((self.active,field), deque(maxlen=32))
                samples.append((frame,stamp,fields[field]))
                value = majority(samples)
                if field == 'animal':
                    positives = [s for s in samples if s[2] not in (None,'нет')]
                    value = majority(positives) or value
                if value is not None and (card['fields'].get(field) is None
                        or (field == 'animal' and card['fields'][field] == 'нет' and value != 'нет')):
                    card['fields'][field] = value
        if card['fields'] == previous:
            return []
        identity = hashlib.sha256(json.dumps(list(self.active)).encode()).hexdigest()[:16]
        return [dict(inspection_id='auto-'+identity, **card['fields'])]
