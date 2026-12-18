"""Estimate court occupancy from persistent foreground silhouettes."""
from collections import deque
from math import hypot, log
import statistics
import subprocess

WIDTH, HEIGHT = 192, 108
PIXELS = WIDTH * HEIGHT
CELL = 2
GRID_WIDTH, GRID_HEIGHT = WIDTH // CELL, HEIGHT // CELL


def decoded_frames(path, fps):
    command = ['ffmpeg', '-v', 'error', '-i', str(path), '-an', '-vf',
               f'fps={fps},scale={WIDTH}:{HEIGHT},format=yuv420p', '-f', 'rawvideo', '-']
    size = PIXELS * 3 // 2
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            frame = process.stdout.read(size)
            if len(frame) != size:
                break
            yield frame
        error = process.stderr.read()
        if process.wait():
            raise RuntimeError(error.decode(errors='replace'))


def background_frame(path, duration):
    # Use the median of widely spaced frames to suppress moving players.
    interval = max(3, duration / 75)
    samples = list(decoded_frames(path, f'1/{interval:.3f}'))
    if len(samples) < 3:
        return None
    return bytes(int(statistics.median(values)) for values in zip(*samples))


def foreground_cells(frame, background):
    cells = set()
    for y in range(int(GRID_HEIGHT * .24), int(GRID_HEIGHT * .96)):
        for x in range(int(GRID_WIDTH * .035), int(GRID_WIDTH * .965)):
            chroma = y * GRID_WIDTH + x
            color_changed = (abs(frame[PIXELS + chroma] - background[PIXELS + chroma]) > 15 or
                             abs(frame[PIXELS + PIXELS // 4 + chroma] - background[PIXELS + PIXELS // 4 + chroma]) > 15)
            pixel = (y * CELL) * WIDTH + x * CELL
            changed = sum(abs(frame[pixel + offset] - background[pixel + offset]) > 22
                          for offset in (0, 1, WIDTH, WIDTH + 1))
            if color_changed or changed >= 2:
                cells.add((x, y))
    return cells


def silhouettes(cells):
    # A background mismatch or a camera obstruction affects a large area.
    if len(cells) > GRID_WIDTH * GRID_HEIGHT * .20:
        return None
    remaining = set(cells)
    boxes = []
    while remaining:
        point = remaining.pop()
        queue = deque([point])
        left = right = point[0]
        top = bottom = point[1]
        area = 0
        while queue:
            x, y = queue.popleft()
            area += 1
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            # Bridge a single-cell hole in clothing and connect diagonal edges.
            for dx, dy in ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1),
                           (-2, 0), (2, 0), (0, -2), (0, 2)):
                neighbour = (x + dx, y + dy)
                if neighbour in remaining:
                    remaining.remove(neighbour)
                    queue.append(neighbour)
        width, height = right - left + 1, bottom - top + 1
        if height >= 5 and width >= 2 and area >= 10 and width <= height * 1.8 and height < GRID_HEIGHT * .65:
            x = (left + right + 1) / (2 * GRID_WIDTH)
            y = (bottom + 1) / GRID_HEIGHT
            if .07 <= x <= .93 and .38 <= y <= .94:
                boxes.append((x, y, width / GRID_WIDTH, height / GRID_HEIGHT))
    return boxes


def side_boundary(frames):
    # The near-side feet appear lower in the image. A modest horizontal term
    # also accounts for the common diagonal view from a rear corner.
    scores = [y - .24 * x for boxes in frames if boxes is not None for x, y, _, _ in boxes]
    if len(scores) < 30:
        return None
    low = sorted(scores)[len(scores) // 5]
    high = sorted(scores)[len(scores) * 4 // 5]
    for _ in range(12):
        split = (low + high) / 2
        left = [score for score in scores if score < split]
        right = [score for score in scores if score >= split]
        if not left or not right:
            return None
        low, high = statistics.mean(left), statistics.mean(right)
    return (low + high) / 2 if high - low >= .09 else None


def player_motion(boxes, fps, side_split):
    """Track silhouettes and distinguish prolonged straight walking from reactive actions."""
    tracks = []
    active = {}
    frame_tracks = []
    for index, frame_boxes in enumerate(boxes):
        frame_boxes = frame_boxes or []
        matches = []
        for track_id, (previous_index, previous) in active.items():
            elapsed = index - previous_index
            if elapsed > 3:
                continue
            for box_id, box in enumerate(frame_boxes):
                distance = hypot((box[0] - previous[0]) * WIDTH / HEIGHT, box[1] - previous[1])
                if distance < max(.035, .28 * max(box[3], previous[3])) * elapsed and .45 < box[3] / previous[3] < 2.2:
                    cost = distance + .06 * abs(log(box[3] / previous[3]))
                    matches.append((cost, track_id, box_id))
        matched, used = set(), set()
        current = []
        for _, track_id, box_id in sorted(matches):
            if track_id in matched or box_id in used:
                continue
            matched.add(track_id)
            used.add(box_id)
            tracks[track_id][index] = frame_boxes[box_id]
            active[track_id] = (index, frame_boxes[box_id])
            current.append(track_id)
        for box_id, box in enumerate(frame_boxes):
            if box_id in used:
                continue
            track_id = len(tracks)
            tracks.append({index: box})
            active[track_id] = (index, box)
            current.append(track_id)
        active = {track_id: item for track_id, item in active.items() if index - item[0] <= 3}
        frame_tracks.append(current)

    walking, reactive, tracked, fast_players, moving_sides, still_players = [], [], [], [], [], []
    radius = max(3, round(fps * .625))
    aspect = WIDTH / HEIGHT
    for index, ids in enumerate(frame_tracks):
        walks = reactions = reliable = fast = still = 0
        sides = set()
        for track_id in ids:
            track = tracks[track_id]
            observed = [(i, track[i]) for i in range(index - radius, index + radius + 1) if i in track]
            if len(observed) < fps or observed[-1][0] - observed[0][0] < fps:
                continue
            reliable += 1
            first, last = observed[0], observed[-1]
            height = statistics.median(box[3] for _, box in observed)
            travel = sum(hypot((right[1][0] - left[1][0]) * aspect, right[1][1] - left[1][1])
                         for left, right in zip(observed, observed[1:]))
            distance = hypot((last[1][0] - first[1][0]) * aspect, last[1][1] - first[1][1])
            speed = distance * fps / (last[0] - first[0]) / height
            straightness = distance / max(.001, travel)
            height_change = (max(box[3] for _, box in observed) - min(box[3] for _, box in observed)) / height
            walks += .18 <= speed <= 1.7 and straightness >= .70
            reactions += speed > 1.7 or (height_change > .34 and straightness < .65)
            # A short velocity window retains a lunge or rapid change of
            # direction that disappears in the longer net displacement.
            short_speeds = []
            for earlier_index, earlier in observed:
                if abs(earlier_index - index) > fps // 2:
                    continue
                later_index = earlier_index + max(2, round(fps * .375))
                later = track.get(later_index)
                if later is not None and abs(later_index - index) <= fps // 2:
                    short_speeds.append(hypot((later[0] - earlier[0]) * aspect, later[1] - earlier[1]) *
                                        fps / (later_index - earlier_index) / height)
            peak = sorted(short_speeds)[int((len(short_speeds) - 1) * .75)] if short_speeds else speed
            is_fast = peak >= .85
            fast += is_fast
            still += peak < .25 and height_change < .25
            if is_fast or peak >= .50 or (height_change >= .30 and straightness < .65):
                x, y, _, _ = track[index]
                sides.add(y - .24 * x >= side_split)
        walking.append(walks)
        reactive.append(reactions)
        tracked.append(reliable)
        fast_players.append(fast)
        moving_sides.append(len(sides))
        still_players.append(still)
    return {'walking_players': walking, 'reactive_players': reactive, 'tracked_players': tracked,
            'fast_players': fast_players, 'moving_sides': moving_sides, 'still_players': still_players}


def extract(path, duration, frames, fps, progress=lambda *_: None):
    background = background_frame(path, duration)
    if background is None:
        return {'court_presence': [], 'court_quality': []}
    progress(.15)
    boxes = []
    for index, frame in enumerate(decoded_frames(path, fps)):
        if index >= frames:
            break
        boxes.append(silhouettes(foreground_cells(frame, background)))
        if (index + 1) % (fps * 10) == 0:
            progress(.15 + .8 * (index + 1) / frames)
    split = side_boundary(boxes)
    if split is None:
        return {'court_presence': [], 'court_quality': []}
    presence, quality = [], []
    for frame_boxes in boxes:
        if frame_boxes is None:
            presence.append(0)
            quality.append(0)
            continue
        sides = [y - .24 * x >= split for x, y, _, _ in frame_boxes]
        presence.append(int(any(sides) and not all(sides)))
        quality.append(1)
    presence.extend([0] * (frames - len(presence)))
    quality.extend([0] * (frames - len(quality)))
    motion = player_motion(boxes, fps, split)
    for values in motion.values():
        values.extend([0] * (frames - len(values)))
    progress(1)
    return {'court_presence': presence, 'court_quality': quality, **motion}
