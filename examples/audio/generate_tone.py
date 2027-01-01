import math
import struct
import wave
from pathlib import Path

OUTPUT = Path(__file__).parent / "tone.wav"

SAMPLE_RATE = 44100
FREQUENCY = 440
DURATION = 1.0
AMPLITUDE = 0.25

frame_count = int(SAMPLE_RATE * DURATION)
samples = bytearray()

for i in range(frame_count):
    t = i / SAMPLE_RATE

    # Fade in and out to prevent abrupt clicking.
    envelope = min(1.0, t / 0.01, (DURATION - t) / 0.02)

    sample = math.sin(2 * math.pi * FREQUENCY * t)
    value = int(sample * AMPLITUDE * envelope * 32767)

    samples.extend(struct.pack("<h", value))

with wave.open(str(OUTPUT), "wb") as file:
    file.setnchannels(1)
    file.setsampwidth(2)
    file.setframerate(SAMPLE_RATE)
    file.writeframes(samples)

print(f"Generated {OUTPUT}")