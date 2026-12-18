"""Local signal extraction and candidate rally detection (no model downloads)."""
from array import array
import math
import statistics
import subprocess

import vision

FEATURE_VERSION = 2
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
    near, far = motion_features(path, lambda seconds: progress(min(.40, seconds / duration * .40)))
    if not near:
        raise RuntimeError('视频中没有可分析的画面')
    audio = audio_features(path, len(near), has_audio)
    features = {'fps': FPS, 'near': [round(x, 5) for x in near],
                'far': [round(x, 5) for x in far], 'audio': audio}
    return enrich(features, path, lambda value: progress(.45 + value * .55), has_audio)


def enrich(features, path, progress=lambda *_: None, has_audio=True):
    """Upgrade the previous motion/audio cache without discarding saved edits."""
    cues = vision.extract(path, len(features['near']), progress)
    return {**features, **cues, 'version': FEATURE_VERSION, 'has_audio': has_audio}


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


def quiet_spans(movement, spread, fps, threshold, spread_limit):
    """Split play into bouts separated by a settled court."""
    quiet = [level < threshold and zones < spread_limit for level, zones in zip(movement, spread)]
    spans = []
    start = 0
    for first, last in runs(quiet, 0):
        if (last - first + 1) / fps < .375:
            continue
        if first > start:
            spans.append((start, first - 1))
        start = last + 1
    if start < len(movement):
        spans.append((start, len(movement) - 1))
    return spans


def landing_boundary(landing, flight, strikes, audio, start, end, fps, strong_threshold):
    """Use a landing candidate only after the last strong contact and flight decline."""
    strong = [index for index in strikes if audio[index] >= strong_threshold]
    if not strong:
        return None
    anchor = strong[-1]
    for index in range(max(start + fps, anchor - 1), min(end + 1, anchor + fps * 4)):
        if not landing[index]:
            continue
        before = sum(value > 0 for value in flight[max(start, index - fps):index + 1])
        after = sum(value > 0 for value in flight[index + 1:index + fps + 1])
        later = sum(value > 0 for value in flight[index + fps + 1:index + fps * 2 + 1])
        if before >= 2 and after <= before and later <= before + 1:
            return index / fps
    return None


def detect(features, duration, sensitivity=.75, pre=1.25, post=1.0):
    fps = features['fps']
    near = smooth(features['near'], 2)
    far = smooth(features['far'], 2)
    if not near:
        return []
    audio = features['audio']
    has_audio = features.get('has_audio', any(audio))
    spread = smooth(features.get('spread', [0.0] * len(near)), 2)
    flight = features.get('flight', [0] * len(near))
    landing = features.get('landing', [0] * len(near))
    near_scale = max(.002, percentile(near, .83))
    far_scale = max(.001, percentile(far, .83))
    movement = [.64 * n / near_scale + .36 * f / far_scale for n, f in zip(near, far)]
    # Sensitivity affects both the minimum activation and the evidence required.
    adjustment = .75 - sensitivity
    quiet_threshold = .45 + adjustment * .16
    activity_threshold = .55 + adjustment * .45
    vigorous_threshold = .80 + adjustment * .60
    weak_threshold = .60 + adjustment * .45
    impact_threshold = 2.4 + adjustment * 1.6
    strong_threshold = impact_threshold + .8
    candidates = []
    for first, last in quiet_spans(movement, spread, fps, quiet_threshold, .30 + adjustment * .14):
        if (last - first + 1) / fps < 1.0:
            continue
        active = [i for i in range(first, last + 1) if movement[i] >= activity_threshold]
        if not active:
            continue
        start, end = active[0], active[-1]
        if (end - start) / fps < .5:
            continue
        peak = max(movement[first:last + 1])
        flight_ratio = sum(value > 0 for value in flight[start:end + 1]) / (end - start + 1)
        settled_before = (min(movement[max(0, start - int(fps * 1.5)):start + 1]) < quiet_threshold)
        # The visible court settling, then a localized action with a contact or
        # short flight, acts as evidence of serve preparation and first shot.
        strikes = [i for i in range(max(0, start - round(fps * .375)), min(len(audio), end + 5))
                   if audio[i] >= impact_threshold and
                   max(movement[max(0, i - fps // 2):i + fps // 2 + 1]) > activity_threshold * .65]
        weak_serve = peak >= weak_threshold and settled_before and flight_ratio >= .50 + adjustment * .25
        if has_audio:
            if not strikes or (peak < vigorous_threshold and not weak_serve):
                continue
        elif peak < vigorous_threshold and not weak_serve:
            continue
        begin = max(0, start / fps - pre)
        finish = min(duration, (end + 1) / fps + post)
        if strikes:
            # Footsteps and retrieving a shuttle can remain highly active after
            # play. Allow a short flight after contact, followed by the chosen buffer.
            finish = min(finish, max((strikes[-1] + 1) / fps + .5 + post, begin + 1.5))
        touchdown = landing_boundary(landing, flight, strikes, audio, start, end, fps, strong_threshold)
        if touchdown is not None:
            finish = min(finish, touchdown + post)
        if finish - begin < 1.2:
            continue
        if candidates and begin <= candidates[-1]['end']:
            candidates[-1]['end'] = round(max(finish, candidates[-1]['end']), 3)
        else:
            candidates.append({'start': round(begin, 3), 'end': round(finish, 3)})
    return candidates
