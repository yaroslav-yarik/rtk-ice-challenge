from io import BytesIO
import wave
import unittest
from unittest.mock import patch

from robot_media import validate_audio
from route_speech import LENGTH_SCALE, PIPER_MODEL, PIPER_PYTHON, inspection_text, synthesize_wav


class RouteSpeechTests(unittest.TestCase):
    def test_all_fields_and_missing_values(self):
        full = inspection_text({"target": "Г4", "plate": "АБ", "marker": "2147483647",
                                "gauge": "зелёный", "animal": "олень"})
        for value in ("гэ четыре", "АБ", "2147483647", "зелёный", "олень"):
            self.assertIn(value, full)
        self.assertNotIn("не считалось", full)
        self.assertIn("не считалось", inspection_text({"target": "А2", "animal": "волк"}))
        self.assertIn("Ничего не удалось распознать", inspection_text({"target": "А4"}))
        self.assertNotIn("<speak>", inspection_text({"plate":"<speak>А-Б</speak>"}))

    def test_dji_wav_and_utf8_synthesis(self):
        def synthesize(command, **options):
            self.assertEqual(command[:5], [PIPER_PYTHON, "-m", "piper", "-m", PIPER_MODEL])
            self.assertEqual(command[command.index("--length-scale") + 1], str(LENGTH_SCALE))
            self.assertGreater(LENGTH_SCALE, 1)
            self.assertEqual(options["input"], "Осмотр завершён.".encode("utf-8"))
            with wave.open(command[command.index("-f")+1], "wb") as wav:
                wav.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(4410))

        with patch("route_speech.subprocess.run", side_effect=synthesize):
            audio = synthesize_wav("Осмотр завершён.")
        validate_audio(audio)
        with wave.open(BytesIO(audio)) as wav:
            self.assertEqual(wav.getnframes(), 4800)

    def test_long_reading_is_rephrased_without_increasing_voice_speed(self):
        calls = []

        def render(command, **options):
            calls.append((list(command), options["input"].decode("utf-8")))
            frames = 22050 * 16 if len(calls) == 1 else 22050 * 2
            with wave.open(command[command.index("-f") + 1], "wb") as wav:
                wav.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(2 * frames))

        reading = {"target": "Г4", "plate": "АБ", "marker": "2147483647",
                   "gauge": "красный", "animal": "олень"}
        with patch("route_speech.subprocess.run", side_effect=render):
            validate_audio(synthesize_wav(inspection_text(reading), executable="python", model="variant.onnx"))
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertIn("variant.onnx", calls[1][0])
        self.assertLess(len(calls[1][1]), len(calls[0][1]))
        for field in ("АБ", "2147483647", "красный", "олень"):
            self.assertIn(field, calls[1][1])
