import io
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import Mock, patch

from robot_media import RobotMedia, validate_audio


def clip(rate=48000, reported_frames=100):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as file:
        file.setparams((1, 2, rate, reported_frames, "NONE", "not compressed"))
        file.writeframes(b"\x00\x00" * reported_frames)
    return buf.getvalue()


class RobotMediaTests(unittest.TestCase):
    def setUp(self):
        self.proto = SimpleNamespace(ProtoSetSystemLed=SimpleNamespace, ProtoPlaySound=SimpleNamespace,
                                     host2byte=lambda a, b: (a, b))
        self.session = SimpleNamespace(protocol=self.proto, healthy=lambda: True,
                                      tripped=SimpleNamespace(value=False), request=Mock())
        self.media = RobotMedia(self.session)

    def test_wave_rejects_bad_sample_rate_and_truncated_pcm(self):
        validate_audio(clip())
        for data in (clip(rate=44100), clip()[:-2]):
            with self.assertRaises(ValueError):
                validate_audio(data)

    def test_led_uses_existing_session_and_all_lights(self):
        self.media.led("0031ff")
        proto, receiver = self.session.request.call_args.args
        self.assertEqual(receiver, (9,0))
        self.assertEqual((proto._r,proto._g,proto._b,proto._comp_mask,proto._effect_mode), (0,49,255,63,1))
        self.media.led("000000")
        self.assertEqual(self.session.request.call_args.args[0]._effect_mode,0)

    def test_upload_error_does_not_play_existing_slot(self):
        with patch("robot_media.FTP", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.media.play(clip())
        self.session.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
