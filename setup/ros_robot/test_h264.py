import unittest
from h264 import nal_units, prepare

SPS = b'\x00\x00\x00\x01\x67\x42\x00\x1f'
PPS = b'\x00\x00\x01\x68\xce'
IDR = b'\x00\x00\x01\x65\x88'
DELTA = b'\x00\x00\x01\x41\x9a'


class H264Tests(unittest.TestCase):
    def test_mixed_start_codes(self):
        self.assertEqual([kind for kind,_ in nal_units(SPS+PPS+IDR)],[7,8,5])

    def test_keyframe_parameter_sets_and_join(self):
        cache = {}
        self.assertEqual(prepare(IDR,cache),(None,True))
        self.assertEqual(prepare(SPS+PPS,cache),(None,False))
        self.assertEqual(prepare(IDR,cache),(SPS+PPS+IDR,True))
        self.assertEqual(prepare(SPS+PPS+IDR,cache),(SPS+PPS+IDR,True))
        self.assertEqual(prepare(DELTA,cache),(DELTA,False))

    def test_partial_parameter_sets_preserve_aud_and_decode_order(self):
        aud=b'\x00\x00\x01\x09\x10'
        for partial in (SPS,PPS):
            packet,key=prepare(aud+partial+IDR,{7:SPS,8:PPS})
            self.assertTrue(key)
            self.assertEqual(packet,aud+SPS+PPS+IDR)

    def test_reject_bad_access_units(self):
        for value in (b'',b'bad',b'\x00\x00\x01', b'x'*(2*1024*1024+1)):
            with self.assertRaises(ValueError):
                nal_units(value)


if __name__ == '__main__':
    unittest.main()
