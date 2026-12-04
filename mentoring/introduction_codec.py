"""Bound the decoder and emit only verified, member-safe derivatives."""
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import os
from pathlib import Path
import resource
import subprocess

from PIL import Image, ImageStat

from .introduction_service import MAX_DURATION_MS, reject, validate_ratio


FORMATS = ['-protocol_whitelist', 'file,pipe', '-format_whitelist', 'mov,matroska,webm']
MAX_PIXELS = 4096 * 4096
MAX_POSTER = 60 * 1024
MAX_GIF = 400 * 1024


def limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (220 * 1024 * 1024, 220 * 1024 * 1024))


def run(args, *, output=None, timeout=150):
    try:
        subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output or subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=timeout, preexec_fn=limits,
                       env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C'})
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        reject('invalid_video', 'This video could not be decoded within the supported limits.')


def metadata(path):
    info = path.parent / 'metadata.json'
    with info.open('wb') as out:
        run(['ffprobe', '-v', 'error', *FORMATS, '-show_streams', '-show_format', '-of', 'json', str(path)], output=out, timeout=20)
    if info.stat().st_size > 512 * 1024:
        reject('invalid_video', 'This file has too much metadata.')
    return json.loads(info.read_text())


def seconds(value):
    try:
        v = Decimal(str(value))
        return v if v.is_finite() else None
    except InvalidOperation:
        return None


def duration(path, streams, capture):
    packets = path.parent / 'timestamps.csv'
    with packets.open('wb') as out:
        run(['ffprobe', '-v', 'error', *FORMATS, '-show_packets', '-show_entries',
             'packet=stream_index,pts_time,duration_time', '-of', 'csv=p=0', str(path)], output=out, timeout=30)
    if packets.stat().st_size > 8 * 1024 * 1024:
        reject('invalid_video', 'The file has too many media samples.')
    indexes = {str(s['index']) for s in streams}
    start, end = None, None
    with packets.open() as handle:
        for line in handle:
            fields = line.strip().split(',')
            if len(fields) < 3 or fields[0] not in indexes:
                continue
            pts = seconds(fields[1])
            if pts is None:
                continue
            # Negative pre-roll is common with AAC. The presented timeline starts at zero.
            pts_end = pts + (seconds(fields[2]) or Decimal(0))
            start = min(start if start is not None else pts, pts)
            end = max(end if end is not None else pts_end, pts_end)
    if start is None or end is None:
        reject('invalid_video', 'This file has no usable timeline.')
    measured = (end - max(start, Decimal(0))) * 1000
    # Container track edits can remove AAC encoder padding; never extend beyond a
    # verified packet timeline, or override the first video track's real duration.
    if measured <= 0 or measured > MAX_DURATION_MS + (1000 if capture else 0):
        reject('video_too_long', 'Choose a video up to one minute long.')
    return max(1, min(MAX_DURATION_MS, int(measured.to_integral_value(rounding='ROUND_CEILING'))))


def inspect(path, capture):
    info = metadata(path)
    streams = info.get('streams') or []
    if len(streams) > 8:
        reject('invalid_video', 'This file has too many media streams.')
    video = next((s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')), None)
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    if not video or video.get('codec_name') not in {'h264', 'hevc', 'vp8', 'vp9', 'av1', 'mpeg4'}:
        reject('unsupported_video', 'Use a supported MP4, MOV or WebM video.')
    width, height = int(video['width']), int(video['height'])
    if min(width, height) < 2 or max(width, height) > 8192 or width * height > MAX_PIXELS:
        reject('invalid_dimensions', 'Choose a smaller video.')
    sar = video.get('sample_aspect_ratio') or '1:1'
    ratio = Fraction(sar.replace(':', '/')) if sar not in {'0:1', 'N/A'} else Fraction(1)
    width = round(width * ratio)
    if min(width, height) < 2 or max(width, height) > 8192 or width * height > MAX_PIXELS:
        reject('invalid_dimensions', 'Choose a smaller video.')
    rotation = next((int(s['rotation']) for s in video.get('side_data_list', []) if 'rotation' in s), 0)
    if rotation % 90:
        reject('unsupported_video', 'Resave the file upright before uploading.')
    if rotation % 180:
        width, height = height, width
    length = duration(path, [video] + ([audio] if audio else []), capture)
    return video, audio, width, height, length


def video_args(path, video, audio):
    args = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror', '-y', '-threads', '2',
            '-filter_threads', '1', *FORMATS, '-i', str(path), '-map', f"0:{video['index']}"]
    if audio:
        args += ['-map', f"0:{audio['index']}"]
    return args


def write_mp4(path, output, video, audio, width, height, length, crop):
    filters = [f'scale={max(2, width // 2 * 2)}:{max(2, height // 2 * 2)}', 'setsar=1']
    if video.get('color_transfer') in {'smpte2084', 'arib-std-b67'}:
        filters += ['zscale=t=linear:npl=100', 'format=gbrpf32le', 'zscale=p=bt709',
                    'tonemap=tonemap=hable:desat=0', 'zscale=t=bt709:m=bt709:r=tv']
    if crop is not None:
        validate_ratio(crop, width, height)
        filters += [f"crop=iw*{crop['width']}:ih*{crop['height']}:iw*{crop['x']}:ih*{crop['y']}", 'scale=720:1280']
    else:
        filters += ['scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2']
    filters += ['setsar=1', 'fps=30:round=up', 'format=yuv420p']
    run(video_args(path, video, audio) + ['-t', f'{length / 1000:.3f}', '-vf', ','.join(filters),
        '-map_metadata', '-1', '-map_chapters', '-1', '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast', '-crf', '24',
        '-maxrate', '3M', '-bufsize', '6M', '-c:a', 'aac', '-ac', '2', '-b:a', '96k', '-movflags', '+faststart', str(output)])
    check = metadata(output)
    vid = next((s for s in check['streams'] if s['codec_type'] == 'video'), {})
    if vid.get('codec_name') != 'h264' or (crop and (vid['width'], vid['height']) != (720, 1280)):
        reject('invalid_video', 'Preparing the playable video failed.')
    actual = seconds(check.get('format', {}).get('duration'))
    if actual is None or actual <= 0 or actual > Decimal('60.040') or abs(actual * 1000 - length) > 150:
        reject('invalid_video', 'The processed video has an invalid duration.')


def card_images(mp4):
    base = mp4.parent
    frames_dir = base / 'frames'
    frames_dir.mkdir()
    run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-threads', '1', '-i', str(mp4), '-an', '-t', '4',
         '-vf', 'fps=8:round=up,scale=144:256', '-threads', '1', str(frames_dir / '%02d.png')], timeout=25)
    files = sorted(frames_dir.glob('*.png'))
    if not files:
        # fps conversion can drop a single very short final frame.
        run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', str(mp4), '-frames:v', '1', '-vf', 'scale=144:256',
             str(frames_dir / '01.png')])
        files = [frames_dir / '01.png']
    frames = []
    for file in files:
        with Image.open(file) as im:
            frames.append(im.convert('RGB'))
    first = next((i for i, frame in enumerate(frames[:9]) if ImageStat.Stat(frame.convert('L')).mean[0] > 18), 0)
    sequence = frames[first:first + 24]
    poster, gif = base / 'poster.jpg', base / 'preview.gif'
    sequence[0].save(poster, quality=84, optimize=True)
    for step, size, colors in ((1, (144, 256), 128), (2, (144, 256), 96), (2, (108, 192), 64), (3, (81, 144), 48)):
        indexed = [im.resize(size).quantize(colors=colors) for im in sequence[::step]]
        indexed[0].save(gif, format='GIF', save_all=True, append_images=indexed[1:], duration=125 * step, optimize=True)
        if gif.stat().st_size <= MAX_GIF:
            break
    with Image.open(poster) as still, Image.open(gif) as animation:
        still.verify()
        animation.seek(animation.n_frames - 1)
        animation.load()
    if poster.stat().st_size > MAX_POSTER or gif.stat().st_size > MAX_GIF:
        reject('invalid_video', 'This preview could not be prepared within the size limit.')
    return poster, gif


def encode(path, crop, capture):
    path = Path(path)
    video, audio, width, height, length = inspect(path, capture)
    kind = 'video' if crop is not None else 'framing'
    mp4 = path.parent / f'{kind}.mp4'
    write_mp4(path, mp4, video, audio, width, height, length, crop)
    files = {kind: (mp4, 'video/mp4')}
    if crop is not None:
        poster, gif = card_images(mp4)
        files.update(poster=(poster, 'image/jpeg'), preview=(gif, 'image/gif'))
    return files, width, height, length
