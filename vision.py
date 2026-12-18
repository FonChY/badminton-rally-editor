"""Conservative, model-free cues for a fixed-camera badminton court.

A shuttle cue is a small bright moving object with a consistent short trajectory.
A landing cue additionally requires a downward trajectory ending at a persistent
bright spot on a locally uniform, coloured court surface. These are candidates,
not object detections with guaranteed identity.
"""
from dataclasses import dataclass
from math import hypot
import re
import subprocess

WIDTH, HEIGHT, FPS = 480, 270, 16
PIXELS = WIDTH * HEIGHT
CHROMA_WIDTH = WIDTH // 2
BRIGHT = bytes(255 if value >= 170 else 0 for value in range(256))
WHITE_RUN = re.compile(b'\xff+')


def patch_count(mask, x, y, radius):
    return sum(mask[row * WIDTH + x - radius:row * WIDTH + x + radius + 1].count(255)
               for row in range(y - radius, y + radius + 1))


def small_objects(luma, mask, previous, previous_luma):
    changed = (int.from_bytes(mask, 'little') & ~int.from_bytes(previous, 'little')).to_bytes(PIXELS, 'little')
    points = []
    for run in WHITE_RUN.finditer(changed):
        if run.end() - run.start() > 5:
            continue
        pixel = (run.start() + run.end() - 1) // 2
        y, x = divmod(pixel, WIDTH)
        if not (.04 * WIDTH < x < .96 * WIDTH and .16 * HEIGHT < y < .91 * HEIGHT):
            continue
        # Reject moving edges of shirts, limbs, nets and white court lines.
        area = patch_count(mask, x, y, 3)
        if not 1 <= area <= 11 or patch_count(changed, x, y, 5) > 14:
            continue
        disturbed = sum(abs(luma[row * WIDTH + col] - previous_luma[row * WIDTH + col]) > 23
                        for row in range(y - 5, y + 6) for col in range(x - 5, x + 6))
        if disturbed > 24:
            continue
        if any(abs(x - px) <= 2 and abs(y - py) <= 2 for px, py in points[-8:]):
            continue
        points.append((x, y))
        if len(points) > 75:
            return []  # camera movement or a crowded/bright frame
    return points


def coloured_floor(frame, x, y):
    # The floor should surround the spot, rather than a moving white shirt.
    if not (.43 * HEIGHT < y < .88 * HEIGHT and 8 < x < WIDTH - 8):
        return False
    u_values, v_values = [], []
    for dx, dy in [(-6, -6), (6, -6), (-6, 6), (6, 6)]:
        offset = (y + dy) // 2 * CHROMA_WIDTH + (x + dx) // 2
        u_values.append(frame[PIXELS + offset])
        v_values.append(frame[PIXELS + PIXELS // 4 + offset])
    return (max(u_values) - min(u_values) < 12 and max(v_values) - min(v_values) < 12
            and (abs(sum(u_values) / 4 - 128) > 12 or abs(sum(v_values) / 4 - 128) > 12))


@dataclass
class Track:
    point: tuple
    previous: tuple
    origin: tuple
    count: int = 1

    @property
    def velocity(self):
        return self.point[0] - self.previous[0], self.point[1] - self.previous[1]


def track_objects(points, tracks, frame, bright):
    available = set(range(len(points)))
    next_tracks, stops = [], []
    strongest = 0
    for track in sorted(tracks, key=lambda item: item.count, reverse=True):
        vx, vy = track.velocity
        speed = hypot(vx, vy)
        x, y = track.point
        target = (x + vx, y + vy)
        distance_limit = min(12, 2 + .30 * speed) if track.count > 1 else 28
        match = min(available, key=lambda index: hypot(points[index][0] - target[0], points[index][1] - target[1]), default=None)
        if match is not None:
            px, py = points[match]
            distance = hypot(px - target[0], py - target[1])
            actual_speed = hypot(px - x, py - y)
            if distance <= distance_limit and 5 <= actual_speed <= 54:
                available.remove(match)
                moved = Track(points[match], track.point, track.origin, track.count + 1)
                next_tracks.append(moved)
                if moved.count >= 4 and speed >= 7 and hypot(px - moved.origin[0], py - moved.origin[1]) >= 24:
                    strongest = max(strongest, min(moved.count, 6))
                continue
        # The trajectory disappears while the last compact spot remains visible.
        # Confirm persistence on the next frame before emitting a landing cue.
        if track.count >= 4 and vy > 3 and speed > 7 and hypot(x - track.origin[0], y - track.origin[1]) >= 24 and coloured_floor(frame, x, y):
            if 1 <= patch_count(bright, x, y, 3) <= 16:
                stops.append((x, y))
    next_tracks.extend(Track(points[index], points[index], points[index]) for index in available)
    return next_tracks, strongest, stops


def zone_activity(luma, previous):
    # Sample the visible court in spatial cells. A low number of disturbed cells
    # is evidence of players settling before a serve, even if one moves a racket.
    active = 0
    for row in range(3):
        for column in range(6):
            y0 = int(HEIGHT * (.30 + row * .19))
            y1 = int(HEIGHT * (.30 + (row + 1) * .19))
            x0 = int(WIDTH * (.05 + column * .15))
            x1 = int(WIDTH * (.05 + (column + 1) * .15))
            changed = count = 0
            for y in range(y0, y1, 4):
                offset = y * WIDTH
                for x in range(x0, x1, 4):
                    changed += abs(luma[offset + x] - previous[offset + x]) > 19
                    count += 1
            active += changed / count >= .035
    return active / 18


def extract(path, frames, progress=lambda *_: None):
    flight = [0] * frames
    landing = [0] * frames
    spread = [0.0] * frames
    command = ['ffmpeg', '-v', 'error', '-i', str(path), '-an', '-vf',
               f'fps={FPS},scale={WIDTH}:{HEIGHT},format=yuv420p', '-f', 'rawvideo', '-']
    previous = previous_luma = prior_luma = None
    tracks, pending = [], []
    frame_size = PIXELS * 3 // 2
    index = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            frame = process.stdout.read(frame_size)
            if len(frame) != frame_size:
                break
            luma = frame[:PIXELS]
            bright = luma.translate(BRIGHT)
            sample = min(frames - 1, index // 2)
            if previous is not None:
                points = small_objects(luma, bright, previous, prior_luma)
                tracks, evidence, stops = track_objects(points, tracks, frame, bright)
                if evidence:
                    flight[sample] = max(flight[sample], evidence)
                if any(1 <= patch_count(bright, x, y, 3) <= 16 for x, y in pending):
                    landing[sample] = 1
                pending = stops
            if index % 2 == 0:
                if previous_luma is not None:
                    spread[sample] = round(zone_activity(luma, previous_luma), 3)
                previous_luma = luma
            previous, prior_luma = bright, luma
            index += 1
            if index % (FPS * 10) == 0:
                progress(min(.99, index / (frames * 2)))
        error = process.stderr.read()
        if process.wait():
            raise RuntimeError(error.decode(errors='replace'))
    progress(1)
    return {'flight': flight, 'landing': landing, 'spread': spread}
