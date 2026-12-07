"""Offline Russian speech for confirmed inspection results."""

from array import array
from io import BytesIO
from pathlib import Path
import subprocess
import sys
import tempfile
import wave


OUTPUT_RATE = 48000
MAX_SECONDS = 15
PIPER_PYTHON = "/home/rtk/rtkbot/private/piper-venv/bin/python"
PIPER_MODEL = "/home/rtk/rtkbot/private/snow-route/voice/ru_RU-dmitri-medium.onnx"
LENGTH_SCALE = 1.16
CELLS = {
    "А2": "а два", "А4": "а четыре",
    "Г2": "гэ два", "Г4": "гэ четыре",
}


def inspection_text(reading):
    target = CELLS.get(reading.get("target"))
    intro = f"Вентиль {target}." if target else "Осмотр завершён."
    parts = []
    plate = reading.get("plate")
    if isinstance(plate, str):
        plate = " ".join("".join(
            c if c.isalpha() or c in "0123456789" else " " for c in plate[:24]
        ).split())
        if plate:
            parts.append(f"Табличка: {plate}.")
    marker = reading.get("marker")
    if (isinstance(marker, str) and 1 <= len(marker) <= 10
            and marker.isascii() and marker.isdecimal() and int(marker) < 2**31):
        parts.append(f"Метка номер {int(marker)}.")
    gauge = reading.get("gauge")
    if gauge in ("красный", "зелёный", "между красным и зелёным"):
        parts.append(f"Манометр: {gauge}.")
    animal = reading.get("animal")
    if animal in ("волк", "олень", "медведь"):
        parts.append(f"Животное: {animal}.")
    if not parts:
        return intro + " Ничего не удалось распознать."
    if len(parts) < 4:
        parts.append("Остальное не считалось.")
    return " ".join([intro, *parts])


class SpeechTooLong(ValueError):
    pass


def _convert_wav(source):
    with wave.open(str(source), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth()) != (1, 2):
            raise ValueError("Синтезатор вернул неподдерживаемый WAV")
        rate, frames = wav.getframerate(), wav.getnframes()
        if not frames:
            raise ValueError("Синтезатор вернул пустой WAV")
        if frames > rate * MAX_SECONDS:
            raise SpeechTooLong("Озвучка должна занимать не более 15 секунд")
        samples = array("h", wav.readframes(frames))
    if len(samples) != frames:
        raise ValueError("Синтезатор вернул неполный WAV")
    if sys.byteorder != "little":
        samples.byteswap()
    frames = round(len(samples) * OUTPUT_RATE / rate)

    def interpolate(frame):
        left, fraction = divmod(frame * rate, OUTPUT_RATE)
        right = min(left + 1, len(samples) - 1)
        return (samples[left] * (OUTPUT_RATE - fraction) + samples[right] * fraction) // OUTPUT_RATE
    converted = array("h", (interpolate(frame) for frame in range(frames)))
    if sys.byteorder != "little":
        converted.byteswap()
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, OUTPUT_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(converted.tobytes())
    return output.getvalue()


def synthesize_wav(text, executable=PIPER_PYTHON, model=PIPER_MODEL):
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "speech.wav"
        command = [str(executable), "-m", "piper", "-m", str(model), "-f", str(source),
                   "--length-scale", str(LENGTH_SCALE), "--sentence-silence", "0.12"]

        def render(phrase):
            subprocess.run(
                command, input=phrase.encode("utf-8"), stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=12, check=True,
            )
            return _convert_wav(source)

        try:
            return render(text)
        except SpeechTooLong:
            compact = (text.replace("Табличка: ", "Код ")
                       .replace("Метка номер ", "Метка ")
                       .replace("Животное: ", "")
                       .replace(" Остальное не считалось.", ""))
            if compact == text:
                raise
            return render(compact)
