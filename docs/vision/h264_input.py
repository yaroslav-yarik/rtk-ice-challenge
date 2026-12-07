"""Passive bounded CompressedVideo ingress. One decoder owner; no SDK or ROS dependency."""
from collections import Counter, deque
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import re
import threading
import time

import av

MAX_AU_BYTES = 2 * 1024 * 1024
MAX_PIXELS = 1280 * 720
START = re.compile(b'\x00\x00\x00?\x01')


def nal_types(data):
    # Same Annex-B boundary rules as setup/ros_robot/h264.py; no import of hardware code.
    starts = []
    for match in START.finditer(data):
        starts.append(match)
        if len(starts) > 64:
            raise ValueError('Too many NAL units')
    if not starts or starts[0].start() != 0:
        raise ValueError('Annex-B required')
    kinds = set()
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        if match.end() >= end or data[match.end()] & 128:
            raise ValueError('Invalid NAL header')
        kind = data[match.end()] & 31
        if not 1 <= kind <= 23:
            raise ValueError('Unsupported NAL type')
        kinds.add(kind)
    return kinds


@dataclass(frozen=True)
class AccessUnit:
    data: bytes
    stamp_ns: int
    arrival_ns: int
    arrival_ros_ns: int
    frame_id: str
    publisher: str
    epoch: int
    seq: int


@dataclass(frozen=True)
class DecodedFrame:
    image: object
    provenance: dict


class H264Input:
    def __init__(self, *, stale_ms=500, queue_depth=4, shared_source_clock=False):
        if type(stale_ms) is not int or not 50 <= stale_ms <= 2000:
            raise ValueError('stale_ms must be 50..2000')
        if type(queue_depth) is not int or not 1 <= queue_depth <= 4:
            raise ValueError('queue_depth must be 1..4')
        self.stale_ns = stale_ms * 1_000_000
        self.depth, self.shared_clock = queue_depth, bool(shared_source_clock)
        self._lock, self._decode_lock = threading.Lock(), threading.Lock()
        self._queue, self._bytes = deque(), 0
        self._epoch, self._seq = 0, 0
        self._latest = None
        self._last_stamp = self._last_arrival = self._publisher = None
        self._need_key, self._reason = True, 'waiting_for_idr'
        self._codec, self._codec_epoch = None, None
        self.counts = Counter()

    def _invalidate(self, reason):
        self._epoch += 1
        self._queue.clear()
        self._bytes = 0
        self._latest = None
        self._need_key, self._reason = True, reason
        self.counts['resets'] += 1

    def invalidate(self, reason):
        with self._lock:
            self._invalidate(reason)

    @property
    def epoch(self):
        with self._lock:
            return self._epoch

    def push(self, data, stamp_ns, arrival_ns, arrival_ros_ns, *, format='h264',
             frame_id='s1_camera_optical_frame', publisher='single-publisher', publisher_count=1):
        if any(type(v) is not int or not 0 <= v < 2**63 for v in (stamp_ns, arrival_ns, arrival_ros_ns)) or stamp_ns == 0:
            self.invalidate('invalid_timestamp')
            return False
        if publisher_count != 1 or not isinstance(publisher, str) or not 1 <= len(publisher) <= 128:
            self.invalidate('multiple_or_unknown_publishers')
            return False
        if format != 'h264' or frame_id != 's1_camera_optical_frame':
            self.invalidate('unsupported_video_contract')
            return False
        if not 1 <= len(data) <= MAX_AU_BYTES:
            self.invalidate('access_unit_size_limit')
            return False
        data = bytes(data)
        try:
            kinds = nal_types(data)
        except ValueError:
            self.invalidate('invalid_access_unit')
            return False
        if not kinds.intersection({1, 5}) or (5 in kinds and not {7, 8} <= kinds):
            self.invalidate('missing_picture_or_parameter_sets')
            return False
        with self._lock:
            if self.shared_clock and not -50_000_000 <= arrival_ros_ns - stamp_ns <= self.stale_ns:
                self._invalidate('source_stamp_not_fresh')
                return False
            if self._publisher is not None and self._publisher != publisher:
                self._invalidate('publisher_changed')
                self._last_stamp = None
            if self._last_arrival is not None and (arrival_ns < self._last_arrival or
                                                   arrival_ns - self._last_arrival > self.stale_ns):
                self._invalidate('stream_gap_or_local_clock_reset')
            if self._last_stamp is not None and stamp_ns <= self._last_stamp:
                self._invalidate('source_clock_reset_or_replay')
                # Preserve the source watermark until a different publisher starts.
                # The replayed/backwards frame is never evidence, even when it is an IDR.
                return False
            if self._last_stamp is not None and self._last_arrival is not None and abs(
                    (stamp_ns - self._last_stamp) - (arrival_ns - self._last_arrival)) > self.stale_ns + 50_000_000:
                self._invalidate('source_clock_discontinuity')
            self._last_stamp, self._last_arrival, self._publisher = stamp_ns, arrival_ns, publisher
            if len(self._queue) >= self.depth:
                self.counts['overflow'] += 1
                self._invalidate('compressed_queue_overflow')
            if self._need_key and not {5, 7, 8} <= kinds:
                self.counts['waiting_drops'] += 1
                return False
            self._need_key = False
            self._seq += 1
            self._queue.append(AccessUnit(data, stamp_ns, arrival_ns, arrival_ros_ns,
                                          frame_id, publisher, self._epoch, self._seq))
            self._bytes += len(data)
            return True

    def decode_next(self, now_ns=None):
        """Only the decoder worker calls this; deterministic manual pumping is available to tests."""
        with self._decode_lock:
            with self._lock:
                if not self._queue:
                    return False
                unit = self._queue.popleft()
                self._bytes -= len(unit.data)
                now = time.monotonic_ns() if now_ns is None else now_ns
                if now - unit.arrival_ns < 0 or now - unit.arrival_ns > self.stale_ns:
                    self._invalidate('stale_compressed_frame')
                    return False
            try:
                if self._codec_epoch != unit.epoch:
                    self._codec = av.CodecContext.create('h264', 'r')
                    self._codec.thread_count = 1
                    self._codec.options = {'max_pixels': str(MAX_PIXELS)}
                    self._codec_epoch = unit.epoch
                packet = av.Packet(unit.data)
                packet.pts = packet.dts = unit.stamp_ns
                packet.time_base = Fraction(1, 1_000_000_000)
                decoded = self._codec.decode(packet)
                if len(decoded) != 1:
                    raise ValueError('Exactly one non-delayed frame per access unit required')
                frame = decoded[0]
                if (int(frame.pict_type) == 3 or frame.pts != unit.stamp_ns or
                        frame.width > 1280 or frame.height > 720 or frame.width * frame.height > MAX_PIXELS):
                    raise ValueError('Unsupported size, B frame or ambiguous timestamp')
                image = frame.to_ndarray(format='bgr24')
                image.flags.writeable = False
            except (ValueError, av.FFmpegError):
                with self._lock:
                    if unit.epoch == self._epoch:
                        self._invalidate('decode_error')
                    self.counts['decode_errors'] += 1
                self._codec, self._codec_epoch = None, None
                return False
            provenance = {'seq': unit.seq, 'stream_epoch': unit.epoch,
                          'source_stamp_ns': unit.stamp_ns, 'source_clock': 'Pi ROS receipt; not exposure',
                          'arrival_mono_ns': unit.arrival_ns, 'arrival_ros_ns': unit.arrival_ros_ns,
                          'source_age_at_arrival_ns': unit.arrival_ros_ns - unit.stamp_ns if self.shared_clock else None,
                          'shared_source_clock': self.shared_clock, 'frame_id': unit.frame_id,
                          'publisher': unit.publisher, 'access_unit_sha256': hashlib.sha256(unit.data).hexdigest(),
                          'width': frame.width, 'height': frame.height}
            with self._lock:
                if unit.epoch != self._epoch:
                    self.counts['obsolete_decodes'] += 1
                    return False
                self._latest = DecodedFrame(image, provenance)
                self._reason = None
                self.counts['decoded'] += 1
                return True

    def fresh(self, frame, now_ns, ros_ns=None):
        return self.fresh_provenance(frame.provenance, now_ns, ros_ns)

    def fresh_provenance(self, p, now_ns, ros_ns=None):
        with self._lock:
            if p['stream_epoch'] != self._epoch:
                return False
        age = now_ns - p['arrival_mono_ns']
        if not 0 <= age <= self.stale_ns:
            return False
        return not self.shared_clock or (ros_ns is not None and -50_000_000 <= ros_ns - p['source_stamp_ns'] <= self.stale_ns)

    def latest(self, now_ns, ros_ns=None):
        with self._lock:
            frame = self._latest
            reason = self._reason
        if frame is not None and not self.fresh(frame, now_ns, ros_ns):
            with self._lock:
                if self._latest is frame:
                    self._invalidate('stale_frame')
            return None, 'stale_frame'
        return (frame, None) if frame is not None else (None, reason or 'insufficient_data')

    def stats(self):
        with self._lock:
            return {'epoch': self._epoch, 'waiting_for_idr': self._need_key,
                    'queue_units': len(self._queue), 'queue_bytes': self._bytes,
                    'decoded_slots': int(self._latest is not None), 'reason': self._reason,
                    'counts': dict(self.counts)}
