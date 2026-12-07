"""Annex-B access-unit checks and cached parameter sets; never decodes pixels."""
import re

START = re.compile(b'\x00\x00\x00?\x01')


def nal_units(data):
    if len(data) > 2 * 1024 * 1024:
        raise ValueError('H264 access unit exceeds 2 MiB')
    starts = list(START.finditer(data))
    if not starts or starts[0].start() != 0:
        raise ValueError('Annex B start code required')
    result = []
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(data)
        if match.end() >= end:
            raise ValueError('Empty H264 NAL unit')
        result.append((data[match.end()] & 31, data[match.start():end]))
    return result


def prepare(data, parameters):
    units = nal_units(data)
    types = {kind for kind, _ in units}
    for kind, unit in units:
        if kind in (7, 8):
            parameters[kind] = unit
    if not types.intersection((1, 5)):
        return None, False
    keyframe = 5 in types
    if keyframe:
        if not all(kind in parameters for kind in (7, 8)):
            return None, True
        if not {7, 8} <= types:
            # AUD precedes parameter sets; parameter sets precede SEI and slices.
            aud = b''.join(unit for kind,unit in units if kind==9)
            sets = b''.join(b''.join(unit for k,unit in units if k==kind) or parameters[kind]
                            for kind in (7,8))
            data = aud + sets + b''.join(unit for kind,unit in units if kind not in (7,8,9))
    return data, keyframe


class _HeaderBits:
    """Read just the bounded start of an Annex-B NAL (ITU-T H.264 sections 7.3.2/7.3.3)."""
    def __init__(self, unit):
        offset=START.match(unit).end()+1
        rbsp=unit[offset:offset+128].replace(b'\x00\x00\x03',b'\x00\x00')
        self.value=int.from_bytes(rbsp,'big')
        self.left=8*len(rbsp)

    def read(self,n):
        if n>self.left:
            raise ValueError('Truncated H264 header')
        self.left-=n
        return (self.value>>self.left)&((1<<n)-1)

    def ue(self):
        zeros=0
        while not self.read(1):
            zeros+=1
            if zeros>31:raise ValueError('Invalid H264 Exp-Golomb code')
        return (1<<zeros)-1+self.read(zeros)


def picture_number(packet, parameters):
    """Return reference frame_num and wrap limit for the S1 progressive I/P stream."""
    try:
        s=_HeaderBits(parameters[7])
        profile=s.read(8);s.read(16);sps_id=s.ue()
        colour_plane=False
        if profile in {44,83,86,100,110,118,122,128,134,135,138,139,144,244}:
            chroma=s.ue()
            if chroma==3:colour_plane=bool(s.read(1))
            s.ue();s.ue();s.read(1)
            if s.read(1):return None  # custom scaling lists: rely on independent IDRs
        width=4+s.ue()
        if not 4<=width<=16:return None
        pps=_HeaderBits(parameters[8]);pps_id=pps.ue()
        if pps.ue()!=sps_id:return None
        for kind,unit in nal_units(packet):
            if kind not in (1,5):continue
            if not unit[START.match(unit).end()] & 0x60:return None
            bits=_HeaderBits(unit);bits.ue()
            if bits.ue()%5 not in (0,2) or bits.ue()!=pps_id:return None
            if colour_plane:bits.read(2)
            return bits.read(width),1<<width
    except (KeyError,ValueError):
        return None
    return None
