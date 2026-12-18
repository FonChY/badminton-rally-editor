"""Local signal extraction and candidate rally detection (no model downloads)."""
from array import array
import math
import statistics
import subprocess

import presence
import vision

FEATURE_VERSION = 5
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
    return enrich(features, path, lambda value: progress(.45 + value * .55), has_audio, duration)


def enrich(features, path, progress=lambda *_: None, has_audio=True, duration=None):
    """Extend an existing cache with the signals needed by the current detector."""
    frames = len(features['near'])
    if not all(key in features for key in ('flight', 'landing', 'spread')):
        features = {**features, **vision.extract(path, frames, lambda value: progress(value * .65))}
    else:
        progress(.65)
    occupancy = presence.extract(path, duration or frames / features['fps'], frames, features['fps'],
                                 lambda value: progress(.65 + value * .35))
    return {**features, **occupancy, 'version': FEATURE_VERSION, 'has_audio': has_audio}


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


def confirmed_pauses(movement, spread, landing, fps, threshold, minimum=.95):
    """Look for a sustained calm court before accepting a cut boundary."""
    quiet = [level < threshold and zones < .28 for level, zones in zip(movement, spread)]
    pauses = []
    for first, last in runs(quiet, 1):
        # A potential touchdown can corroborate a real pause. It cannot stop an
        # active exchange by itself.
        touchdown = any(landing[max(0, first - fps):first + 1])
        hold = minimum - .15 if touchdown else minimum
        if (last - first + 1) / fps >= hold:
            pauses.append((first, last))
    return pauses


def court_bounds(features, pauses, fps, frames):
    """Find the occupied portion of a stationary court, allowing short occlusion."""
    occupied = features.get('court_presence', [])
    quality = features.get('court_quality', [])
    # Footage with an unstable or indeterminate view uses activity evidence.
    if not occupied or not quality or sum(occupied) / len(occupied) < .40 or sum(quality) / len(quality) < .70:
        return 0, frames
    window = fps * 2
    confirmed = [i for i in range(len(occupied) - window + 1)
                 if sum(occupied[i:i + window]) >= window * .80]
    if not confirmed:
        return 0, frames
    ready = confirmed[0]
    gate = next((first for first, _ in pauses if first >= ready), ready) if ready > fps * 3 else 0
    # A prolonged loss of occupied court sides near the end commonly means
    # players have left. A couple of seconds protect the final exchange.
    last_ready = confirmed[-1] + window
    trailing = occupied[last_ready:]
    trailing_quality = quality[last_ready:]
    empty_tail = (len(trailing) > fps * 3 and sum(trailing) / len(trailing) < .20 and
                  sum(trailing_quality) / len(trailing_quality) >= .75)
    close = min(frames, last_ready + fps * 2) if empty_tail else frames
    return gate, close


def play_support(movement, near, far, audio, fps, sensitivity):
    """Find sustained movement and clustered racket-like contacts."""
    threshold = 1.08 - sensitivity * .55
    audio_threshold = 4.2 - sensitivity * 2.3
    impacts = [False] * len(movement)
    for index, peak in enumerate(audio):
        if peak >= audio_threshold and max(max(n, f) for n, f in zip(
                near[max(0, index - fps):index + fps + 1],
                far[max(0, index - fps):index + fps + 1])) > threshold * .65:
            impacts[index] = True
    support = [False] * len(movement)
    for first, last in runs(impacts, int(fps * 2.6)):
        if last > first and last - first >= fps * .35:
            for i in range(max(0, first - 2), min(len(support), last + 3)):
                support[i] = True
    for first, last in runs([value > threshold for value in movement], int(fps * .60)):
        if (last - first + 1) / fps >= 1.35 and (
                max(movement[first:last + 1]) >= threshold * 1.48 or any(impacts[first:last + 1])):
            for i in range(first, last + 1):
                support[i] = True
    return support


def light_rallies(movement, spread, flight, audio, fps, sensitivity, has_audio):
    """Recover exchanges that begin softly after players settle for a serve."""
    adjustment = .75 - sensitivity
    quiet_threshold = .45 + adjustment * .16
    activity_threshold = .55 + adjustment * .45
    vigorous_threshold = .80 + adjustment * .60
    weak_threshold = .60 + adjustment * .45
    impact_threshold = 2.4 + adjustment * 1.6
    quiet = [level < quiet_threshold and zones < .30 + adjustment * .14
             for level, zones in zip(movement, spread)]
    spans = []
    start = 0
    for first, last in runs(quiet, 0):
        if (last - first + 1) / fps >= .375:
            if first > start:
                spans.append((start, first - 1))
            start = last + 1
    if start < len(movement):
        spans.append((start, len(movement) - 1))
    recovered = []
    for first, last in spans:
        if (last - first + 1) / fps < 1.0:
            continue
        active = [i for i in range(first, last + 1) if movement[i] >= activity_threshold]
        if not active or active[-1] - active[0] < fps * .5:
            continue
        begin, end = active[0], active[-1]
        peak = max(movement[first:last + 1])
        flight_ratio = sum(value > 0 for value in flight[begin:end + 1]) / (end - begin + 1)
        settled = min(movement[max(0, begin - int(fps * 1.5)):begin + 1]) < quiet_threshold
        weak_serve = peak >= weak_threshold and settled and flight_ratio >= .50 + adjustment * .25
        contact = any(audio[i] >= impact_threshold and
                      max(movement[max(0, i - fps // 2):i + fps // 2 + 1]) > activity_threshold * .65
                      for i in range(max(0, begin - round(fps * .375)), min(len(audio), end + 5)))
        if (peak >= vigorous_threshold or weak_serve) and (contact or not has_audio):
            # Keep motion through the end of the exchange. The last contact
            # timestamp is evidence of play, rather than an end timestamp.
            recovered.append((begin, end))
    return recovered


def merge_ranges(ranges, gap=0):
    combined = []
    for start, end in sorted(ranges):
        if combined and start <= combined[-1][1] + gap:
            combined[-1][1] = max(combined[-1][1], end)
        else:
            combined.append([start, end])
    return combined


def protect_active_end(end, movement, spread, audio, pauses, fps, close, post, threshold):
    """Avoid a cut if clear play-like activity continues across its boundary."""
    boundary = min(close, round(end * fps))
    following = movement[boundary:min(close, boundary + fps)]
    if not following:
        return end
    # If the proposed cut is already in a verified pause, preserve the gap.
    if any(first <= boundary <= last for first, last in pauses):
        return end
    ongoing = sum(value >= threshold for value in following) >= max(2, fps * .55)
    contact = any(audio[i] >= 2.4 and movement[i] > .45
                  for i in range(boundary, min(close, boundary + fps)))
    if not ongoing and not contact:
        return end
    # A less intense but sustained movement reduction is sufficient after
    # the conservative tail guard: the export still includes the post buffer.
    relaxed = [movement[i] < threshold * .92 and spread[i] < .33 and audio[i] < 2.4
               for i in range(boundary, close)]
    next_pause = next((boundary + first for first, last in runs(relaxed, 1)
                       if (last - first + 1) / fps >= .75), close)
    return min(close / fps, max(end, next_pause / fps + post))


def recovery_spans(features, pauses, movement, audio, fps):
    """Link settled court pauses to straight walking that precedes the next serve."""
    walking = features.get('walking_players')
    reactive = features.get('reactive_players')
    tracked = features.get('tracked_players')
    if not walking or not reactive or not tracked:
        return [(first, last, False) for first, last in pauses]
    walking = smooth(walking, fps // 2)
    reactive = smooth(reactive, fps // 2)
    tracked = smooth(tracked, fps // 2)
    returning = [walks >= 1.0 and reactions <= .30 and reliable >= 1.5 and .35 <= level <= 1.5 and audio[i] < 3.2
                 for i, (walks, reactions, reliable, level) in enumerate(zip(walking, reactive, tracked, movement))]
    walks = [(first, last) for first, last in runs(returning, fps // 2)
             if (last - first + 1) / fps >= 1.5 and max(audio[first:last + 1]) < 3.2]
    recovery = []
    for first, last in pauses:
        start = first
        for walk_start, walk_end in walks:
            if walk_start >= first:
                break
            if walk_end >= first - 2 * fps and max(audio[walk_start:first + 1]) < 3.2:
                between = slice(walk_end + 1, first + 1)
                if statistics.mean(reactive[between] or [0]) <= .55 and max(movement[between] or [0]) < 1.45:
                    start = min(start, walk_start)
        has_walk = start < first
        if recovery:
            previous = recovery[-1]
            gap = start - previous[1] - 1
            between = slice(previous[1] + 1, start)
            # Walking between two calm intervals can be retrieval or resetting
            # positions rather than another short rally.
            if (has_walk and 0 < gap <= fps * 3 and max(audio[between], default=0) < 3.2 and
                    statistics.mean(reactive[between] or [0]) <= .45 and
                    statistics.mean(walking[between] or [0]) >= .55 and max(movement[between], default=0) < 1.45):
                previous[1] = last
                previous[2] = True
                continue
            if gap <= 0:
                previous[1] = max(previous[1], last)
                previous[2] = previous[2] or has_walk
                continue
        recovery.append([start, last, has_walk])
    return recovery


def independent_exchanges(first, last, primary, fps):
    """Check that a short pause lies between distinct activity bouts."""
    return any(left[1] < first + fps // 4 and right[0] > last - fps // 4 and
               first - left[1] <= fps * 3 and right[0] - last <= fps * 3
               for left, right in zip(primary, primary[1:]))


def split_recoveries(candidates, recovery, primary, movement, audio, fps, pre, post):
    """Keep separate rounds even when their requested buffers would overlap."""
    gaps = []
    for first, last, has_walk in recovery:
        length = (last - first + 1) / fps
        definite = has_walk or length >= pre + post + .75
        distinct = length >= 1.5 and independent_exchanges(first, last, primary, fps)
        if not definite and not distinct:
            continue
        if length < 1.25:
            continue
        # Preserve a short removable pause; shorten only buffer time that lies
        # inside the verified between-round interval.
        buffer = min(pre + post, max(0, length - min(.75, length * .40)))
        factor = buffer / (pre + post) if pre + post else 0
        begin = first / fps + post * factor
        end = (last + 1) / fps - pre * factor
        impact_threshold = 3.2 if has_walk else 2.4
        movement_threshold = .45 if has_walk else .35
        if any(audio[i] >= impact_threshold and movement[i] > movement_threshold for i in range(
                max(0, round(begin * fps)), min(len(audio), round(end * fps)))):
            continue
        gaps.append((begin, end, has_walk))
    result = []
    for begin, end in candidates:
        cursor = begin
        for gap_start, gap_end, has_walk in gaps:
            if gap_end <= cursor or gap_start >= end:
                continue
            if cursor + .8 <= gap_start and gap_end <= end - .8:
                result.append((cursor, gap_start))
                cursor = gap_end
            elif has_walk and cursor + .8 <= gap_start < end <= gap_end:
                end = gap_start
            elif has_walk and gap_start <= cursor < gap_end <= end - .8:
                cursor = gap_end
            elif has_walk and gap_start <= cursor and end <= gap_end:
                cursor = end
                break
        if end - cursor >= .8:
            result.append((cursor, end))
    return result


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
    near = [value / near_scale for value in near]
    far = [value / far_scale for value in far]
    movement = [.64 * n + .36 * f for n, f in zip(near, far)]
    adjustment = .75 - sensitivity
    pauses = confirmed_pauses(movement, spread, landing, fps, .48 + adjustment * .16)
    gate, close = court_bounds(features, pauses, fps, len(movement))
    support = play_support(movement, near, far, audio, fps, sensitivity)
    primary = [(first, last) for first, last in runs(support, int(fps * 1.3)) if (last - first + 1) / fps >= 1.2]
    ranges = list(primary)
    for first, last in light_rallies(movement, spread, flight, audio, fps, sensitivity, has_audio):
        overlap = [(start, end) for start, end in primary if first <= end and last >= start]
        if not overlap:
            ranges.append((first, last))
        else:
            # Soft-motion evidence can restore a short missed start or finish
            # adjacent to the stronger exchange without absorbing a long
            # interval of walking between points.
            start, end = overlap[0][0], overlap[-1][1]
            if first < start and start - first <= fps * 1.5:
                ranges.append((first, start))
            if last > end and last - end <= fps * 2.5:
                ranges.append((end, last))
    ranges = merge_ranges([(max(gate, first), min(close - 1, last)) for first, last in ranges
                          if min(close - 1, last) - max(gate, first) >= fps * .6])
    candidates = []
    continuation_threshold = .64 + adjustment * .30
    horizon = max(1, round(fps * (2.0 - adjustment * .40)))
    for first, last in ranges:
        # Look for a confirmed calm period after the final evidence. When the
        # court is still active, retain continuing movement near the boundary.
        pause = next((start for start, stop in pauses if last - fps // 2 <= start <= last + horizon), None)
        if pause is not None:
            last = max(last, pause - 1)
        else:
            continued = [i for i in range(last + 1, min(close, last + horizon + 1))
                         if movement[i] >= continuation_threshold or
                         (audio[i] >= 2.4 and movement[i] > .40)]
            if continued:
                last = continued[-1]
        begin = max(0, gate / fps, first / fps - pre)
        end = min(duration, close / fps, (last + 1) / fps + post)
        end = min(duration, protect_active_end(end, movement, spread, audio, pauses, fps, close, post, continuation_threshold))
        if end - begin >= .8:
            candidates.append((begin, end))
    # Preserve continuous exchanges when two sets of evidence leave only a
    # very short hole, including momentary stillness between shots.
    merged = merge_ranges(candidates, 1.0 + sensitivity * .35)
    recovery = recovery_spans(features, pauses, movement, audio, fps)
    separated = split_recoveries(merged, recovery, primary, movement, audio, fps, pre, post)
    candidates = [{'start': round(start, 3), 'end': round(end, 3)} for start, end in separated]
    from review import refine_candidates
    return refine_candidates(features, candidates, duration, pre, post)
