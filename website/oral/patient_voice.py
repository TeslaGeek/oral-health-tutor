import base64
import json
import os
from time import monotonic

from websockets.sync.client import connect


TTS_MODEL = "eleven_v4_turbo"
CHARLOTTE_VOICE_ID = "h8eW5xfRUGVJrZhAFxqK"  # Isla
TTS_SETTINGS = {"stability": 0.13, "similarity_boost": 0.75, "speed": 1.0}
TTS_URL = "wss://api.elevenlabs.io/v1/text-to-dialogue/stream-input"
TTS_TIMEOUT_SECONDS = 12


def stream_patient_audio(text: str):
    """Yield base64 PCM at 22,050 Hz from one ElevenLabs dialogue turn."""
    key = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ORAL_ELEVENLABS_VOICE_ID", CHARLOTTE_VOICE_ID)
    if not key or not voice_id:
        raise RuntimeError("Patient speech has no provider configuration")

    zero_retention = os.getenv("ORAL_ELEVENLABS_ZERO_RETENTION", "1")
    if zero_retention not in {"0", "1"}:
        raise RuntimeError("Patient speech has an invalid retention setting")

    deadline = monotonic() + TTS_TIMEOUT_SECONDS
    url = f"{TTS_URL}?model_id={TTS_MODEL}&output_format=pcm_22050&language_code=en"
    if zero_retention == "1":
        url += "&enable_logging=false"
    with connect(url, additional_headers={"xi-api-key": key}, open_timeout=5, close_timeout=0.1) as socket:
        socket.send(json.dumps({"voices": [voice_id], "voice_settings": TTS_SETTINGS}))
        socket.send(json.dumps({"inputs": [{"text": text, "voice_id": voice_id}]}))
        socket.send('{"close_socket":true}')

        received_audio = False
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Patient speech timed out")
            frame = json.loads(socket.recv(timeout=remaining))
            if frame.get("error"):
                raise RuntimeError("Speech provider rejected the turn")
            if audio := frame.get("audio"):
                pcm = base64.b64decode(audio, validate=True)
                if len(pcm) % 2:
                    raise ValueError("Speech provider returned incomplete PCM")
                received_audio = True
                yield audio
            if frame.get("is_final"):
                if not received_audio:
                    raise RuntimeError("Speech provider returned no audio")
                return
