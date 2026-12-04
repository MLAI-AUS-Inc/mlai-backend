"""Create editable timed captions entirely inside the mentor media worker."""
import json
import os
import subprocess
import wave

from .introduction_codec import metadata, run
from .introduction_service import validate_cues
from .service import MentoringError


def transcribe(video, duration_ms):
    if not any(s['codec_type'] == 'audio' for s in metadata(video)['streams']):
        return [], '', True
    audio = video.with_name('audio.wav')
    run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(video), '-vn', '-ar', '16000', '-ac', '1',
         '-c:a', 'pcm_s16le', str(audio)], timeout=30)
    with wave.open(str(audio), 'rb') as pcm:
        if not any(pcm.readframes(pcm.getnframes())):
            return [], '', True
    output = video.with_name('transcript')
    subprocess.run(['whisper-cli', '-m', os.environ.get('MENTOR_INTRO_WHISPER_MODEL', '/opt/whisper/base.bin'),
                    '-l', 'auto', '-t', '2', '-ng', '-ml', '76', '-sow', '-oj', '-of', str(output), '-f', str(audio)],
                   check=True, timeout=240, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        result = json.loads(output.with_suffix('.json').read_text())
        return timed_cues(result, duration_ms)
    except (KeyError, TypeError, ValueError, MentoringError) as error:
        raise RuntimeError('Could not read generated captions') from error


def timed_cues(result, duration_ms):
    cues = []
    for segment in result['transcription']:
        start = max(cues[-1]['end_ms'] if cues else 0, segment['offsets']['from'])
        end = min(duration_ms, segment['offsets']['to'])
        text = segment['text'].strip()
        if text and end > start:
            cues.append({'start_ms': start, 'end_ms': end, 'text': text})
    if not cues:
        # Audible recordings can contain music or ambient sound without transcribable words.
        return [{'start_ms': 0, 'end_ms': duration_ms, 'text': '[Audio without detected speech]'}], 'en', False
    return validate_cues({'cues': cues, 'language': result['result']['language']}, duration_ms)
