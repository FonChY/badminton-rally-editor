"""Local signal extraction and candidate rally detection (no model downloads)."""
from array import array
import math
import statistics
import subprocess

FPS = 8
WIDTH, HEIGHT = 192, 108


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]


def smooth(values, radius):
    sums = [0.0]
    for value in values:
        sums.append(sums[-1] + value)
    return [(sums[min(len(values), i + radius + 1)] - sums[max(0, i - radius)]) /
            (min(len(values), i + radius + 1) - max(0, i - radius))
            for i in range(len(values))]


def motion_features(path, progress):
    # The lower portion of a typical baseline-camera frame contains the court.
    # Smaller distant players receive their own region so their motion is not
    # overwhelmed by the nearer players.
    court = [(y * WIDTH + x) for y in range(int(HEIGHT * .28), int(HEIGHT * .93))
             for x in range(int(WIDTH * .05), int(WIDTH * .90))]
    distant = [(y * WIDTH + x) for y in range(int(HEIGHT * .28), int(HEIGHT * .62))
               for x in range(int(WIDTH * .49), int(WIDTH * .91))]
    command = ['ffmpeg', '-v', 'error', '-i', str(path), '-an', '-vf',
               f'fps={FPS},scale={WIDTH}:{HEIGHT},format=gray', '-f', 'rawvideo', '-']
    near_values, far_values = [], []
    previous = None
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            frame = process.stdout.read(WIDTH * HEIGHT)
            if len(frame) != WIDTH * HEIGHT:
                break
            if previous is None:
                previous = frame
            near_values.append(sum(abs(frame[pixel] - previous[pixel]) > 17 for pixel in court) / len(court))
            far_values.append(sum(abs(frame[pixel] - previous[pixel]) > 17 for pixel in distant) / len(distant))
            previous = frame
            if len(near_values) % (FPS * 10) == 0:
                progress(len(near_values) / FPS)
        error = process.stderr.read()
        if process.wait():
            raise RuntimeError(error.decode(errors='replace'))
    return near_values, far_values


def audio_features(path, frames, has_audio):
    if not has_audio:
        return [0.0] * frames
    command = ['ffmpeg', '-v', 'error', '-i', str(path), '-map', '0:a:0', '-vn',
               '-ac', '1', '-ar', '16000', '-af', 'highpass=f=1400,lowpass=f=6800',
               '-f', 's16le', '-']
    # 25ms energy is short enough to retain a racket impact.
    levels = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            block = process.stdout.read(800)
            if not block:
                break
            samples = array('h', block[:len(block) // 2 * 2])
            levels.append(math.sqrt(sum(value * value for value in samples) / max(1, len(samples))))
        error = process.stderr.read()
        if process.wait():
            raise RuntimeError(error.decode(errors='replace'))
    floor = max(12, percentile(levels, .60))
    peaks = [0.0] * frames
    for index, level in enumerate(levels):
        if index < 2 or index >= len(levels) - 2:
            continue
        local = statistics.median(levels[max(0, index - 30):index] + levels[index + 1:index + 31])
        ratio = level / max(floor, local)
        # Sharp local maxima help suppress voices and constant room reverberation.
        if level >= max(levels[index - 2:index + 3]) and ratio > 1.8:
            frame = min(frames - 1, index // 5)
            peaks[frame] = max(peaks[frame], round(ratio, 2))
    return peaks


def extract(path, duration, has_audio, progress=lambda *_: None):
    near, far = motion_features(path, lambda seconds: progress(min(.92, seconds / duration * .92)))
    if not near:
        raise RuntimeError('视频中没有可分析的画面')
    progress(.94)
    audio = audio_features(path, len(near), has_audio)
    progress(1)
    return {'fps': FPS, 'near': [round(x, 5) for x in near],
            'far': [round(x, 5) for x in far], 'audio': audio}


def runs(mask, max_gap):
    groups = []
    for index, value in enumerate(mask):
        if not value:
            continue
        if groups and index - groups[-1][1] <= max_gap + 1:
            groups[-1][1] = index
        else:
            groups.append([index, index])
    return groups


def detect(features, duration, sensitivity=.75, pre=1.25, post=1.0):
    fps = features['fps']
    near = smooth(features['near'], 2)
    far = smooth(features['far'], 2)
    audio = features['audio']
    near_scale = max(.002, percentile(near, .83))
    far_scale = max(.001, percentile(far, .83))
    movement = [max(n / near_scale, f / far_scale) for n, f in zip(near, far)]
    combined = [(.64 * n / near_scale + .36 * f / far_scale) for n, f in zip(near, far)]
    # A transient is only considered when it is accompanied by nearby court motion.
    audio_threshold = 4.2 - sensitivity * 2.3
    motion_threshold = 1.08 - sensitivity * .55
    active = [m > motion_threshold for m in combined]
    impacts = [False] * len(near)
    for index, peak in enumerate(audio):
        if peak < audio_threshold:
            continue
        if max(movement[max(0, index - fps): index + fps + 1]) > motion_threshold * .65:
            impacts[index] = True
    # A rally is usually a chain of impacts or a sustained, vigorous movement burst.
    support = [False] * len(near)
    for first, last in runs(impacts, int(fps * 2.6)):
        if last > first and last - first >= fps * .35:
            for index in range(max(0, first - 2), min(len(support), last + 3)):
                support[index] = True
    for first, last in runs(active, int(fps * .60)):
        length = (last - first + 1) / fps
        peak = max(combined[first:last + 1])
        if length >= 1.35 and (peak >= motion_threshold * 1.48 or any(impacts[first:last + 1])):
            for index in range(first, last + 1):
                support[index] = True
    candidates = []
    for first, last in runs(support, int(fps * 1.3)):
        if (last - first + 1) / fps < 1.2:
            continue
        start = max(0, first / fps - pre)
        end = min(duration, (last + 1) / fps + post)
        if candidates and start <= candidates[-1]['end']:
            candidates[-1]['end'] = round(end, 3)
        else:
            candidates.append({'start': round(start, 3), 'end': round(end, 3)})
    return candidates
