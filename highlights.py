"""Find post-rally gestures on a finished montage and render tracked close-ups."""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading

import media

POSE_FPS = 5
POSE_VERSION = 3
VIDEO_EXTENSIONS = {'.mp4', '.mov', '.m4v'}


def exported_videos():
    return [path.name for path in sorted(media.EXPORTS.glob('*.mp4'), key=lambda p: p.stat().st_mtime, reverse=True)
            if '_closeups_' not in path.stem]


def imported_videos():
    registry = media.CACHE / 'highlight-imports.json'
    if not registry.is_file():
        return []
    return [path for path in json.loads(registry.read_text()) if Path(path).is_file()]


def register_import(path):
    path = str(path)
    paths = [previous for previous in imported_videos() if previous != path]
    media.CACHE.mkdir(exist_ok=True)
    media.atomic_json(media.CACHE / 'highlight-imports.json', [path, *paths])


def checked_video_path(path):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError('请选择本地 MP4、MOV 或 M4V 视频文件')
    return path


def pose_executable():
    if sys.platform != 'darwin' or not shutil.which('swiftc'):
        raise RuntimeError('自动姿态识别需要 macOS Vision 和 Swift 编译工具；仍可手动添加特写')
    source = media.ROOT / 'pose.swift'
    folder = media.CACHE / 'pose-tools'
    folder.mkdir(parents=True, exist_ok=True)
    binary = folder / 'pose'
    if not binary.exists() or binary.stat().st_mtime_ns < source.stat().st_mtime_ns:
        result = subprocess.run(['swiftc', '-O', str(source), '-o', str(binary)], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or '无法编译本地人物姿态识别工具')
    return binary


def pose_frames(info, folder, progress):
    cache = folder / 'pose-frames.json'
    if cache.is_file():
        saved = json.loads(cache.read_text())
        if saved.get('version') == POSE_VERSION:
            return saved['frames']
    progress(.02, '正在准备本地人物姿态识别')
    binary = pose_executable()
    frames = []
    with tempfile.TemporaryFile(mode='w+') as errors:
        with subprocess.Popen([str(binary), info['path'], str(POSE_FPS)], stdout=subprocess.PIPE,
                              stderr=errors, text=True) as process:
            for line in process.stdout:
                frame = json.loads(line)
                frames.append(frame)
                if len(frames) % POSE_FPS == 0:
                    progress(min(.90, .05 + frame['time'] / info['duration'] * .85), '正在识别集锦中的球员姿态与运动')
            if process.wait():
                errors.seek(0)
                raise RuntimeError(errors.read().strip() or '姿态识别失败')
    media.atomic_json(cache, {'version': POSE_VERSION, 'frames': frames})
    return frames


def detect_scene_cuts(info, folder):
    cache = folder / 'scene-cuts.json'
    if cache.is_file():
        return json.loads(cache.read_text())['cuts']
    # Fixed-court videos have very subtle edits. Compare the strongest abrupt
    # frame changes with the ordinary motion scores rather than using a
    # theatrical scene-change threshold designed for different locations.
    result = subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-i', info['path'], '-an', '-sn',
                             '-vf', 'scale=320:-2,scdet=t=0,metadata=print:file=-', '-f', 'null', '-'],
                            capture_output=True, text=True, check=True)
    scores = []
    time = None
    for line in result.stdout.splitlines():
        match = re.search(r'pts_time:([\d.e+-]+)', line)
        if match:
            time = float(match[1])
        elif time is not None and line.startswith('lavfi.scd.score='):
            scores.append((time, float(line.split('=', 1)[1])))
    threshold = .45
    if len(scores) >= 20:
        threshold = max(threshold, statistics.quantiles([score for _, score in scores], n=20)[-1] * 3)
    groups = []
    for time, score in scores:
        if score < threshold or not .3 < time < info['duration'] - .3:
            continue
        if groups and time - groups[-1][-1][0] < .35:
            groups[-1].append((time, score))
        else:
            groups.append([(time, score)])
    cuts = [round(max(group, key=lambda pair: pair[1])[0], 3) for group in groups]
    media.atomic_json(cache, {'cuts': cuts})
    return cuts


def cut_times(info, folder):
    timeline = folder / 'rally-timeline.json'
    if timeline.is_file():
        return json.loads(timeline.read_text())['cuts']
    # Existing exports predate the exact output timeline metadata. Their
    # saved original clip lengths estimate cuts to within a few video frames.
    for path in media.CACHE.glob('*/last-export.json'):
        try:
            saved = json.loads(path.read_text())
            if Path(saved['output']).resolve() != Path(info['path']):
                continue
            lengths = [clip['end'] - clip['start'] for clip in saved['clips']]
            total = sum(lengths)
            return [sum(lengths[:index]) / total * info['duration'] for index in range(1, len(lengths))] if total else []
        except (KeyError, OSError, ValueError):
            continue
    return detect_scene_cuts(info, folder)


def point(person, name, confidence=.25):
    value = person.get(name)
    if value and value['confidence'] >= confidence and 0 <= value['x'] <= 1 and 0 <= value['y'] <= 1:
        return value['x'], value['y']
    return None


def distance(first, second, aspect):
    return math.hypot((first[0] - second[0]) * aspect, first[1] - second[1])


def body(person, aspect):
    root, neck = point(person, 'root'), point(person, 'neck')
    if not root or not neck or not .04 < root[0] < .96 or not .30 < root[1] < .91:
        return None
    torso = distance(root, neck, aspect)
    if not .022 < torso < .22 or root[1] - neck[1] < torso * .30:
        return None
    nose = point(person, 'nose')
    ankles = [p for name in ('leftAnkle', 'rightAnkle') if (p := point(person, name))]
    top = nose[1] - torso * .18 if nose else neck[1] - torso * .45
    bottom = max(p[1] for p in ankles) if ankles else root[1] + torso * 1.25
    center = (root[0], max(0, min(1, (top + bottom) / 2)))
    arms = []
    for side in ('left', 'right'):
        wrist, elbow, shoulder = (point(person, side + name) for name in ('Wrist', 'Elbow', 'Shoulder'))
        if not wrist or not elbow or not shoulder:
            continue
        reach = distance(wrist, neck, aspect) / torso
        high = wrist[1] < shoulder[1] - .10 * torso and elbow[1] < shoulder[1] + .40 * torso
        # A hand holding a racket against the head is a common non-celebration.
        above_head = bool(nose and wrist[1] < nose[1] - .12 * torso)
        away_from_head = abs(wrist[0] - neck[0]) * aspect > .42 * torso or above_head
        extended = wrist[1] < root[1] - .25 * torso and reach > .75
        arms.append({'wrist': wrist, 'high': high and away_from_head and reach > .60,
                     'extended': extended,
                     'relative_y': (wrist[1] - neck[1]) / torso,
                     'side': side})
    spread = False
    if len(arms) == 2 and all(arm['extended'] for arm in arms):
        left, right = sorted((arm['wrist'] for arm in arms))
        spread = (left[0] < neck[0] < right[0] and (right[0] - left[0]) * aspect > 1.65 * torso
                  and max(left[1], right[1]) < neck[1] + torso * .45)
    return {'root': root, 'neck': neck, 'center': center, 'torso': torso, 'arms': arms,
            'spread': spread, 'raised': sum(arm['high'] for arm in arms),
            'feet': statistics.mean(p[1] for p in ankles) if len(ankles) == 2 else None}


def track_people(frames, cuts, aspect):
    tracks = defaultdict(list)
    active = {}
    group = -1
    next_id = 0
    for frame in frames:
        time = frame['time']
        current_group = bisect_right(cuts, time)
        if current_group != group:
            active.clear()
            group = current_group
        observations = [b for person in frame['people'] if (b := body(person, aspect))]
        matches = []
        for tid, previous in active.items():
            gap = time - previous['time']
            if gap > .65:
                continue
            for index, observation in enumerate(observations):
                separation = distance(previous['root'], observation['root'], aspect)
                ratio = observation['torso'] / previous['torso']
                if .55 < ratio < 1.8 and separation < max(.055, previous['torso'] * .85) + gap * .10:
                    matches.append((separation + .035 * abs(math.log(ratio)), tid, index))
        used_tracks, used_observations = set(), set()
        assignments = {}
        for _, tid, index in sorted(matches):
            if tid not in used_tracks and index not in used_observations:
                assignments[index] = tid
                used_tracks.add(tid)
                used_observations.add(index)
        for index, observation in enumerate(observations):
            if index not in assignments:
                assignments[index] = next_id
                next_id += 1
            tid = assignments[index]
            observation.update(time=time, id=tid, group=group)
            active[tid] = observation
            tracks[tid].append(observation)
        active = {tid: previous for tid, previous in active.items() if time - previous['time'] <= .65}
    return tracks


def near_tail(observation, boundaries):
    return 0 <= boundaries[observation['group']] - observation['time'] <= 2.5


def runs(observations, max_gap=.45):
    result = []
    for observation in observations:
        if not result or observation['time'] - result[-1][-1]['time'] > max_gap:
            result.append([])
        result[-1].append(observation)
    return result


def reversals(values, threshold):
    direction = count = 0
    anchor = values[0]
    for value in values[1:]:
        change = value - anchor
        if abs(change) < threshold:
            continue
        sign = 1 if change > 0 else -1
        if direction and direction != sign:
            count += 1
        direction = sign
        anchor = value
    return count


def event_for(samples, track, boundaries, reason, score, zoom):
    first, last = samples[0], samples[-1]
    lower = boundaries[first['group'] - 1] if first['group'] else 0
    upper = boundaries[first['group']]
    start = max(lower, first['time'] - .35)
    end = min(upper, last['time'] + .65)
    if end - start < 1.8:
        start = max(lower, end - 1.8)
    if end - start < .65:
        return None
    path = []
    for pose in track:
        if not start - .25 <= pose['time'] <= end + .25:
            continue
        x, y = pose['center']
        if path:
            x = path[-1][1] * .35 + x * .65
            y = path[-1][2] * .35 + y * .65
        path.append([round(pose['time'], 3), round(x, 4), round(y, 4)])
    if not path:
        return None
    # Interpolation between sampled center points gives a stable motion path.
    path = path[::2] + ([path[-1]] if len(path) % 2 == 0 else [])
    x, y = (statistics.mean(p[index] for p in path) for index in (1, 2))
    return {'start': round(start, 3), 'end': round(end, 3), 'x': round(x, 4), 'y': round(y, 4),
            'zoom': zoom, 'path': path, 'reason': reason, 'score': score, 'enabled': True}


def candidates(frames, info, cuts):
    aspect = info['width'] / info['height']
    boundaries = cuts + [info['duration']]
    tracks = track_people(frames, cuts, aspect)
    proposals = []
    for tid, poses in tracks.items():
        for series in runs([p for p in poses if p['spread'] or p['raised'] == 2]):
            tail = any(near_tail(p, boundaries) for p in series)
            span = series[-1]['time'] - series[0]['time']
            open_arms = any(p['spread'] for p in series)
            minimum = 2 if tail and open_arms else 3 if tail else 5
            if len(series) < minimum or span < (.16 if minimum == 2 else .35 if tail else .75):
                continue
            # Repeated open arms or both hands up are more distinctive than a single smash.
            reason = '双臂张开，疑似庆祝' if open_arms else '持续双手举起，疑似庆祝'
            event = event_for(series, poses, boundaries, reason,
                              78 if tail else 68, 2.3)
            if event:
                proposals.append(event)
        # Look for repeated alternating arm and body motion in a small area.
        for index, pose in enumerate(poses):
            tail = near_tail(pose, boundaries)
            if cuts and not tail:
                continue
            window = [p for p in poses[max(0, index - 12):index + 1] if pose['time'] - p['time'] <= 2.4]
            if len(window) < 8 or window[-1]['time'] - window[0]['time'] < 1.4:
                continue
            size = statistics.median(p['torso'] for p in window)
            if max(p['root'][0] for p in window) - min(p['root'][0] for p in window) > size * 1.1:
                continue
            if sum(any(a['extended'] for a in p['arms']) for p in window) < len(window) * .55:
                continue
            motion = reversals([p['root'][1] for p in window], size * .22)
            sway = reversals([p['root'][0] * aspect for p in window], size * .30)
            feet = [p['feet'] for p in window if p['feet'] is not None]
            foot_motion = reversals(feet, size * .22) if len(feet) >= 5 else 0
            arm_motion = 0
            for side in ('left', 'right'):
                values = [a['relative_y'] for p in window for a in p['arms'] if a['side'] == side]
                if len(values) >= 5:
                    arm_motion += reversals(values, .45)
            if max(motion, sway, foot_motion) >= (2 if tail else 3) and arm_motion >= (3 if tail else 4):
                event = event_for(window, poses, boundaries,
                                  '局部反复跳动及挥臂，疑似舞动', 65, 2.2)
                if event:
                    proposals.append(event)
    # Choose the clearest overlapping gesture instead of switching targets mid-shot.
    chosen = []
    for proposal in sorted(proposals, key=lambda e: (-e['score'], e['start'])):
        if not any(proposal['start'] < other['end'] + .20 and other['start'] < proposal['end'] + .20 for other in chosen):
            chosen.append(proposal)
    return sorted(chosen, key=lambda event: event['start'])


def validate_events(events, duration):
    if not isinstance(events, list):
        raise ValueError('特写必须为列表')
    validated = []
    for event in events:
        start, end, x, y, zoom = (float(event[key]) for key in ('start', 'end', 'x', 'y', 'zoom'))
        if not all(math.isfinite(value) for value in (start, end, x, y, zoom)):
            raise ValueError('请填写有效的特写时间、中心和倍率')
        if not 0 <= start < end <= duration + .001 or end - start < .4 or not 0 <= x <= 1 or not 0 <= y <= 1 or not 1.1 <= zoom <= 3:
            raise ValueError('特写至少 0.4 秒，中心为 0–100%，放大倍率为 1.1–3 倍')
        path = []
        for sample in event.get('path', []):
            time, px, py = map(float, sample)
            if all(math.isfinite(v) for v in (time, px, py)) and 0 <= time <= duration + .3 and 0 <= px <= 1 and 0 <= py <= 1:
                path.append([time, px, py])
        path.sort()
        validated.append({'start': round(start, 3), 'end': round(min(end, duration), 3), 'x': round(x, 4), 'y': round(y, 4),
                          'zoom': round(zoom, 2), 'path': path, 'reason': str(event.get('reason', '手动特写'))[:100],
                          'score': int(event.get('score', 0)), 'enabled': bool(event.get('enabled', True))})
    validated.sort(key=lambda event: event['start'])
    active = [event for event in validated if event['enabled']]
    if any(right['start'] < left['end'] for left, right in zip(active, active[1:])):
        raise ValueError('启用的特写时间不能重叠，请调整边界')
    return validated


def path_expression(event, axis):
    index = 1 if axis == 'x' else 2
    path = event['path']
    if not path:
        return f'{event[axis]:.5f}'
    shift = event[axis] - statistics.mean(p[index] for p in path)
    coords = [(p[0], min(1, max(0, p[index] + shift))) for p in path]
    expression = f'{coords[-1][1]:.5f}'
    for (t0, v0), (t1, v1) in reversed(list(zip(coords, coords[1:]))):
        if t1 <= t0:
            continue
        expression = f'if(lt(ot,{t1:.3f}),{v0:.5f}+({v1-v0:.5f})*clip((ot-{t0:.3f})/{t1-t0:.3f},0,1),{expression})'
    return expression


def zoom_filter(info, events):
    # FFmpeg evaluates these expressions for each output frame. The cosine
    # transition avoids a sudden jump from the wide shot to the tracked crop.
    zoom = '1'
    x, y = '.5', '.5'
    for event in reversed(events):
        start, end = event['start'], event['end']
        ramp = min(.38, (end - start) / 3)
        ease = f'(1-cos(PI*clip(min((ot-{start:.3f})/{ramp:.3f},({end:.3f}-ot)/{ramp:.3f}),0,1)))/2'
        when = f'between(ot,{start:.3f},{end:.3f})'
        zoom = f'if({when},1+({event["zoom"]-1:.3f})*{ease},{zoom})'
        x = f'if({when},{path_expression(event, "x")},{x})'
        y = f'if({when},{path_expression(event, "y")},{y})'
    width, height, fps = info['width'], info['height'], info['fps']
    return (f"fps={fps},zoompan=z='{zoom}':x='clip(iw*({x})-iw/zoom/2,0,iw-iw/zoom)'"
            f":y='clip(ih*({y})-ih/zoom/2,0,ih-ih/zoom)':d=1:s={width}x{height}:fps={fps},format=yuv420p")


def render_closeups(info, events, progress):
    active = [event for event in events if event['enabled']]
    if not active:
        raise ValueError('请至少启用一个特写')
    media.EXPORTS.mkdir(exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    output = media.EXPORTS / f'{Path(info["name"]).stem}_closeups_{stamp}.mp4'
    with tempfile.TemporaryDirectory(prefix='closeups-', dir=media.EXPORTS) as directory:
        working = Path(directory)
        script = working / 'zoom.txt'
        binary = media.video_binary(info)
        decode, pipeline = media.pipeline(info, preview=False, binary=binary)
        script.write_text(pipeline[1] + ',' + zoom_filter(info, active), encoding='utf-8')
        encoder = pipeline[2:pipeline.index('-pix_fmt')]
        color = pipeline[pipeline.index('-color_primaries'):] if '-color_primaries' in pipeline else []
        audio = ['-c:a', 'copy'] if not info['has_audio'] or all(codec == 'aac' for codec in info.get('audio_codecs', ['aac'])) else ['-c:a', 'aac', '-b:a', '192k']
        pending = working / 'result.mp4'
        media.ffmpeg([*decode, '-i', info['path'], '-map', '0:v:0', '-map', '0:a?', '-map', '0:s?',
                      '-/vf', str(script), *encoder, '-pix_fmt', 'yuv420p', *color, *audio, '-c:s', 'copy',
                      '-movflags', '+faststart', str(pending)], info['duration'],
                     lambda value: progress(value * .99, '正在渲染跟随人物的平滑特写'), binary=binary)
        shutil.move(pending, output)
        sidecar = Path(info['path']).with_suffix('.srt')
        if sidecar.is_file():
            shutil.copyfile(sidecar, output.with_suffix('.srt'))
    return output


class HighlightProject:
    def __init__(self):
        self.lock = threading.RLock()
        self.info = self.folder = self.output = self.preview = None
        self.events = []
        self.cuts = []
        self.analyzed = False
        self.job = {'status': 'idle', 'progress': 0, 'message': '选择已导出集锦，或直接导入剪辑好的视频'}

    def snapshot(self):
        with self.lock:
            return {'files': exported_videos(), 'imports': imported_videos(), 'source': self.info, 'events': self.events,
                    'preview': bool(self.preview and self.preview.is_file()), 'analyzed': self.analyzed,
                    'cuts': self.cuts, 'job': self.job.copy(), 'output': str(self.output) if self.output else None,
                    'output_subtitle': bool(self.output and self.output.with_suffix('.srt').is_file())}

    def progress(self, progress, message):
        with self.lock:
            self.job.update(progress=progress, message=message)

    def fail(self, error):
        with self.lock:
            self.job = {'status': 'error', 'progress': 0, 'message': str(error)}

    def start(self, filename, force=False):
        if filename not in exported_videos():
            raise ValueError('请选择已导出的集锦视频')
        self.start_path(media.EXPORTS / filename, force)

    def start_path(self, path, force=False):
        path = checked_video_path(path)
        with self.lock:
            if self.job['status'] == 'running':
                raise ValueError('请等待当前集锦任务结束')
            self.begin(path, force)

    def begin(self, path, force=False):
        self.info = self.folder = self.output = self.preview = None
        self.events = []
        self.analyzed = False
        self.job = {'status': 'running', 'progress': 0, 'message': '正在读取剪辑视频'}
        threading.Thread(target=self.prepare, args=(path, force), daemon=True).start()

    def receive_upload(self, filename, stream, length):
        if Path(filename).name != filename or '\\' in filename or Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError('请选择 MP4、MOV 或 M4V 视频文件')
        if length <= 0:
            raise ValueError('视频文件为空')
        with self.lock:
            if self.job['status'] == 'running':
                raise ValueError('请等待当前集锦任务结束')
            self.job = {'status': 'running', 'progress': 0, 'message': '正在将视频保存到本机'}
        directory = media.CACHE / 'uploaded-highlights'
        temporary = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            remaining = length
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
                temporary = Path(output.name)
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError('视频传输中断，请重新选择文件')
                    output.write(block)
                    digest.update(block)
                    remaining -= len(block)
                    self.progress(1 - remaining / length, '正在将视频保存到本机')
            media.probe(temporary)
            folder = directory / digest.hexdigest()
            folder.mkdir(exist_ok=True)
            path = folder / filename
            if not path.is_file() or path.stat().st_size != length:
                temporary.replace(path)
            with self.lock:
                self.begin(path)
        except Exception as error:
            self.fail(error)
            raise ValueError(f'导入视频失败：{error}') from error
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    def prepare(self, path, force):
        try:
            info = media.probe(path)
            folder = media.cache_for(info)
            original = Path(info['path'])
            external = original.parent != media.EXPORTS.resolve()
            with self.lock:
                self.info, self.folder = info, folder
                if external:
                    register_import(original)
            if external or original.suffix.lower() != '.mp4':
                self.progress(.01, '正在生成兼容浏览器的特写预览')
                preview = media.preview_video(info, folder, lambda value: self.progress(.01 + .09 * value, '正在生成兼容浏览器的特写预览'))
            else:
                preview = original
            with self.lock:
                self.preview = preview
            self.progress(.12, '正在查找剪辑视频中的原有切点')
            cuts = cut_times(info, folder)
            with self.lock:
                self.cuts = cuts
            saved_path = folder / 'closeup-edits.json'
            if saved_path.is_file() and not force:
                saved = json.loads(saved_path.read_text())
                events = validate_events(saved['events'], info['duration'])
                output = Path(saved['output']) if saved.get('output') else None
                with self.lock:
                    self.events = events
                    self.output = output if output and output.is_file() else None
                    self.analyzed = True
                    self.job = {'status': 'ready', 'progress': 1, 'message': '已恢复集锦特写记录'}
                return
            frames = pose_frames(info, folder, lambda value, message: self.progress(.15 + .83 * value, message))
            self.progress(.94, '正在复查庆祝和舞动，过滤普通击球及走位')
            events = validate_events(candidates(frames, info, cuts), info['duration'])
            with self.lock:
                self.events = events
                self.analyzed = True
                self.save()
                message = f'找到 {len(events)} 处疑似庆祝动作，请预览确认' if events else '没有找到明确庆祝动作，可手动添加特写'
                self.job = {'status': 'ready', 'progress': 1, 'message': message}
        except Exception as error:
            self.fail(error)

    def save(self):
        media.atomic_json(self.folder / 'closeup-edits.json', {'events': self.events, 'output': str(self.output) if self.output else None})

    def edit(self, events):
        with self.lock:
            if not self.info or not self.folder or self.job['status'] == 'running':
                raise ValueError('请先选择集锦并等待任务结束')
            validated = validate_events(events, self.info['duration'])
            if validated != self.events or not self.analyzed:
                self.events = validated
                self.output = None
                self.save()
            self.analyzed = True
            return '特写修改已保存'

    def start_render(self):
        with self.lock:
            if self.job['status'] == 'running' or not self.info or not any(e['enabled'] for e in self.events):
                raise ValueError('请先启用可导出的特写片段')
            self.job = {'status': 'running', 'progress': 0, 'message': '正在准备特写视频'}
            info, events = self.info.copy(), [event.copy() for event in self.events]
        threading.Thread(target=self.render, args=(info, events), daemon=True).start()

    def render(self, info, events):
        try:
            output = render_closeups(info, events, self.progress)
            with self.lock:
                self.output = output
                self.save()
                self.job = {'status': 'ready', 'progress': 1, 'message': '已生成带特写的集锦视频'}
        except Exception as error:
            self.fail(error)
