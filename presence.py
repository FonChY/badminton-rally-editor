"""Estimate court occupancy from persistent foreground silhouettes."""
from collections import deque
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
    progress(1)
    return {'court_presence': presence, 'court_quality': quality}
