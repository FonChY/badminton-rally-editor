"""Launch the local badminton rally editor."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import unquote
import webbrowser

import detector
import media
import review
import subtitles
import highlights

DEFAULT_SOURCE = Path.home() / 'Downloads' / 'IMG_5747_20261217.MOV'
WEB = media.ROOT / 'web'
DEFAULT_PARAMS = {'sensitivity': .75, 'pre': 1.25, 'post': 1.0}


def validated_params(raw):
    params = {key: float(raw[key]) for key in DEFAULT_PARAMS}
    if not (0 <= params['sensitivity'] <= 1 and 0 <= params['pre'] <= 5 and 0 <= params['post'] <= 5):
        raise ValueError('请检查识别参数（缓冲时间为 0–5 秒）')
    return params


def validated_clips(raw, duration):
    clips = []
    for clip in raw:
        start, end = float(clip['start']), float(clip['end'])
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= duration + .001):
            raise ValueError('片段时间超出原视频范围，或者结束时间小于开始时间')
        if end - start < .1:
            raise ValueError('每个片段至少保留 0.1 秒')
        clips.append({'start': round(start, 3), 'end': round(min(end, duration), 3)})
    clips.sort(key=lambda clip: clip['start'])
    if any(right['start'] < left['end'] for left, right in zip(clips, clips[1:])):
        raise ValueError('片段时间存在重叠，请先调整边界')
    return clips


def compare_clips(current, automatic):
    current_length = sum(clip['end'] - clip['start'] for clip in current)
    automatic_length = sum(clip['end'] - clip['start'] for clip in automatic)
    overlap = sum(max(0, min(left['end'], right['end']) - max(left['start'], right['start']))
                  for left in current for right in automatic)
    union = current_length + automatic_length - overlap
    return {'automatic_length': round(automatic_length, 3),
            'current_only': round(max(0, current_length - overlap), 3),
            'automatic_only': round(max(0, automatic_length - overlap), 3),
            'overlap': round(overlap, 3),
            'iou': overlap / union if union else 1.0}


class Project:
    def __init__(self):
        self.lock = threading.RLock()
        self.info = None
        self.folder = None
        self.features = None
        self.clips = []
        self.automatic = []
        self.params = DEFAULT_PARAMS.copy()
        self.job = {'status': 'idle', 'progress': 0, 'message': '请选择原视频'}
        self.output = None
        self.output_subtitle = None
        self.cues = None
        self.subtitle_language = 'zh'
        self.subtitle_profile = 'distant'
        self.highlight = highlights.HighlightProject()

    def update(self, progress, message):
        with self.lock:
            self.job.update(progress=progress, message=message)

    def fail(self, error):
        with self.lock:
            self.job = {'status': 'error', 'progress': 0, 'message': str(error)}

    def snapshot(self):
        with self.lock:
            return {'source': self.info, 'clips': self.clips, 'params': self.params, 'job': self.job.copy(),
                    'preview': bool(self.folder and (self.folder / 'preview.mp4').exists()),
                    'analyzed': self.features is not None,
                    'automatic': self.automatic,
                    'comparison': compare_clips(self.clips, self.automatic),
                    'output': str(self.output) if self.output else None,
                    'output_subtitle': str(self.output_subtitle) if self.output_subtitle else None,
                    'subtitles': self.cues, 'subtitle_language': self.subtitle_language,
                    'subtitle_profile': self.subtitle_profile,
                    'subtitle_burn_available': bool(subtitles.burn_encoder()),
                    'highlight': self.highlight.snapshot()}

    def start(self, source):
        with self.lock:
            if self.job['status'] == 'running':
                raise ValueError('请等待当前任务结束')
            self.info = self.folder = self.features = self.output = None
            self.output_subtitle = self.cues = None
            self.subtitle_language = 'zh'
            self.subtitle_profile = 'distant'
            self.clips = []
            self.automatic = []
            self.params = DEFAULT_PARAMS.copy()
            self.job = {'status': 'running', 'progress': 0, 'message': '正在读取原视频'}
        threading.Thread(target=self.prepare, args=(source,), daemon=True).start()

    def prepare(self, source):
        try:
            info = media.probe(source)
            folder = media.cache_for(info)
            with self.lock:
                self.info, self.folder = info, folder
            self.update(.02, '正在生成浏览器预览')
            preview = media.preview_video(info, folder, lambda value: self.update(.02 + value * .43, '正在生成浏览器预览'))
            feature_path = folder / 'features.json'
            self.update(.45, '正在分析球场运动与击球声')
            if feature_path.exists():
                features = json.loads(feature_path.read_text())
                if features.get('version') != detector.FEATURE_VERSION:
                    self.update(.45, '正在分析球场人员到位与回合连续性')
                    features = detector.enrich(features, preview,
                        lambda value: self.update(.45 + value * .54, '正在分析球场人员到位与回合连续性'),
                        info['has_audio'], info['duration'])
                    media.atomic_json(feature_path, features)
            else:
                features = detector.extract(preview, info['duration'], info['has_audio'],
                                            lambda value: self.update(.45 + value * .54, '正在分析球场人员到位、运动与击球声'))
                media.atomic_json(feature_path, features)
            with self.lock:
                self.features = features
                edit_path = folder / 'edits.json'
                if edit_path.exists():
                    saved = json.loads(edit_path.read_text())
                    self.params = validated_params(saved['params'])
                    self.clips = validated_clips(saved['clips'], info['duration'])
                else:
                    self.clips = detector.detect(features, info['duration'], **self.params)
                    self.save()
                self.automatic = detector.detect(features, info['duration'], **self.params)
                subtitle_path = folder / 'subtitles.json'
                if subtitle_path.exists():
                    saved_subtitles = json.loads(subtitle_path.read_text(encoding='utf-8'))
                    self.subtitle_language = subtitles.language_code(saved_subtitles['language'])
                    self.subtitle_profile = subtitles.profile_code(saved_subtitles.get('profile', 'distant'))
                    self.cues = subtitles.validate_cues(saved_subtitles['cues'], info['duration'])
                export_path = folder / 'last-export.json'
                if export_path.exists():
                    saved_export = json.loads(export_path.read_text())
                    output = Path(saved_export['output'])
                    subtitle_match = (saved_export.get('subtitles') is None or
                                      saved_export['subtitles'] == self.cues)
                    if saved_export['clips'] == self.clips and subtitle_match and output.is_file():
                        self.output = output
                        if saved_export.get('subtitles') is not None and output.with_suffix('.srt').is_file():
                            self.output_subtitle = output.with_suffix('.srt')
                self.job = {'status': 'ready', 'progress': 1, 'message': '可以预览、复核和导出片段'}
        except Exception as error:
            self.fail(error)

    def require_ready(self):
        if self.job['status'] == 'running' or not self.features:
            raise ValueError('视频尚未完成分析')

    def save(self):
        media.atomic_json(self.folder / 'edits.json', {'clips': self.clips, 'params': self.params})

    def invalidate_output(self):
        self.output = self.output_subtitle = None

    def redetect(self, params):
        with self.lock:
            self.require_ready()
            updated_params = validated_params(params)
            media.atomic_json(self.folder / 'previous-edits.json', {'clips': self.clips, 'params': self.params})
            self.params = updated_params
            self.automatic = detector.detect(self.features, self.info['duration'], **self.params)
            self.clips = [clip.copy() for clip in self.automatic]
            self.save()
            self.invalidate_output()
            self.job = {'status': 'ready', 'progress': 1, 'message': '已重新生成候选片段'}

    def compare(self, params):
        with self.lock:
            self.require_ready()
            self.automatic = detector.detect(self.features, self.info['duration'], **validated_params(params))
            return '已更新自动候选对比，当前保留片段仍已保存'

    def review_clip(self, index):
        with self.lock:
            self.require_ready()
            if not isinstance(index, int) or not 0 <= index < len(self.clips):
                raise ValueError('片段不存在，请重新选择')
            clip = self.clips[index].copy()
            lower = self.clips[index - 1]['end'] if index else 0
            upper = self.clips[index + 1]['start'] if index + 1 < len(self.clips) else self.info['duration']
            result = review.Review(self.features).review_clip(clip, self.params['pre'], self.params['post'], lower, upper)
            result['index'] = index
            result['original'] = clip
            return result

    def edit(self, clips):
        with self.lock:
            self.require_ready()
            self.clips = validated_clips(clips, self.info['duration'])
            self.save()
            self.invalidate_output()

    def edit_boundary(self, index, start, end):
        with self.lock:
            self.require_ready()
            if not isinstance(index, int) or not 0 <= index < len(self.clips):
                raise ValueError('片段不存在，请重新选择')
            updated = validated_clips([{'start': start, 'end': end}], self.info['duration'])[0]
            if index and updated['start'] < self.clips[index - 1]['end']:
                raise ValueError('开始时间与前一个片段重叠，请调整开始时间')
            clips = [clip.copy() for clip in self.clips]
            clips[index] = updated
            shifted = removed = 0
            if index + 1 < len(clips) and updated['end'] > clips[index + 1]['start']:
                resume = round(updated['end'] + 1.0, 3)
                while index + 1 < len(clips) and clips[index + 1]['start'] < resume:
                    next_clip = clips[index + 1]
                    if round(next_clip['end'] - resume, 3) < .1:
                        clips.pop(index + 1)
                        removed += 1
                    else:
                        next_clip['start'] = resume
                        shifted = 1
                        break
            self.edit(clips)
            messages = []
            if shifted:
                messages.append(f'下一片段起点已顺延至 {resume:.3f} 秒')
            if removed:
                messages.append(f'已移除 {removed} 个被覆盖或剩余不足 0.1 秒的片段')
            return '；'.join(messages) or '边界已保存'

    def save_subtitles(self, cues, language, profile):
        validated = subtitles.validate_cues(cues, self.info['duration'])
        media.atomic_json(self.folder / 'subtitles.json', {'cues': validated, 'language': language, 'profile': profile})
        self.cues, self.subtitle_language, self.subtitle_profile = validated, language, profile
        self.invalidate_output()

    def edit_subtitles(self, cues):
        with self.lock:
            self.require_ready()
            self.save_subtitles(cues, self.subtitle_language, self.subtitle_profile)
            return '字幕已保存'

    def start_subtitles(self, language, profile):
        with self.lock:
            self.require_ready()
            if not self.info['has_audio']:
                raise ValueError('原视频没有音轨，无法自动识别字幕')
            language = subtitles.language_code(language)
            profile = subtitles.profile_code(profile)
            self.job = {'status': 'running', 'progress': 0, 'message': '正在准备本地字幕识别'}
            info = self.info.copy()
        threading.Thread(target=self.transcribe, args=(info, language, profile), daemon=True).start()

    def transcribe(self, info, language, profile):
        try:
            cues = subtitles.transcribe(info, media.CACHE / 'models', language, self.update, profile)
            with self.lock:
                self.save_subtitles(cues, language, profile)
                message = f'已本地识别 {len(cues)} 条字幕，可预览和校对' if cues else '未识别到足够清晰的人声，可切换识别模式或手动添加字幕'
                self.job = {'status': 'ready', 'progress': 1, 'message': message}
        except Exception as error:
            self.fail(error)

    def current_srt(self):
        with self.lock:
            if self.cues is None:
                return None
            return subtitles.srt_text(subtitles.remap(self.cues, self.clips))

    def start_export(self, clips, subtitle_mode='none'):
        with self.lock:
            self.require_ready()
            if subtitle_mode not in ('none', 'soft', 'hard'):
                raise ValueError('请选择有效的字幕导出方式')
            if subtitle_mode != 'none' and self.cues is None:
                raise ValueError('请先生成或保存字幕')
            if subtitle_mode == 'hard' and not subtitles.burn_encoder():
                raise ValueError('硬字幕需要 ffmpeg-full，请安装后重启，或选择可开关字幕')
            self.edit(clips)
            if not self.clips:
                raise ValueError('请至少保留一个片段')
            self.job = {'status': 'running', 'progress': 0, 'message': '正在准备导出'}
            info, clips = self.info.copy(), [clip.copy() for clip in self.clips]
            cues = [cue.copy() for cue in self.cues] if subtitle_mode != 'none' else None
            language = self.subtitle_language
        threading.Thread(target=self.render, args=(info, clips, cues, subtitle_mode, language), daemon=True).start()

    def render(self, info, clips, cues, subtitle_mode, language):
        try:
            output = media.export_video(info, clips, self.update, cues, subtitle_mode, language)
            with self.lock:
                media.atomic_json(self.folder / 'last-export.json', {'clips': clips, 'output': str(output),
                                 'subtitles': cues, 'subtitle_mode': subtitle_mode})
                self.output = output
                self.output_subtitle = output.with_suffix('.srt') if cues is not None else None
                self.job = {'status': 'ready', 'progress': 1, 'message': '已导出剪辑视频'}
        except Exception as error:
            self.fail(error)


class Handler(BaseHTTPRequestHandler):
    project = Project()

    def log_message(self, *_):
        pass

    def respond_json(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, mime, head=False, download=False):
        if not path or not path.is_file():
            self.send_error(404)
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        partial = self.headers.get('Range')
        if partial:
            match = re.fullmatch(r'bytes=(\d*)-(\d*)', partial)
            if not match or not (match[1] or match[2]):
                self.send_error(416)
                return
            if match[1]:
                start = int(match[1])
                end = min(end, int(match[2])) if match[2] else end
            else:
                start = max(0, size - int(match[2]))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.end_headers()
                return
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'no-store')
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        if download:
            self.send_header('Content-Disposition', f'attachment; filename="{download}"')
        self.end_headers()
        if head:
            return
        try:
            with path.open('rb') as stream:
                stream.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    block = stream.read(min(1024 * 256, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def get(self, head=False):
        route = self.path.split('?', 1)[0]
        if route == '/api/state' and not head:
            self.respond_json(self.project.snapshot())
            return
        if route == '/preview':
            folder = self.project.folder
            self.send_file(folder / 'preview.mp4' if folder else None, 'video/mp4', head)
            return
        if route == '/export':
            self.send_file(self.project.output, 'video/mp4', head, download='badminton-rallies.mp4')
            return
        if route == '/export-subtitles':
            self.send_file(self.project.output_subtitle, 'application/x-subrip; charset=utf-8', head,
                           download='badminton-rallies.srt')
            return
        if route == '/highlight/source':
            self.send_file(self.project.highlight.preview, 'video/mp4', head)
            return
        if route == '/highlight/export':
            self.send_file(self.project.highlight.output, 'video/mp4', head, download='badminton-closeups.mp4')
            return
        if route == '/highlight/subtitles':
            output = self.project.highlight.output
            self.send_file(output.with_suffix('.srt') if output else None, 'application/x-subrip; charset=utf-8',
                           head, download='badminton-closeups.srt')
            return
        if route == '/subtitles':
            text = self.project.current_srt()
            if text is None:
                self.send_error(404)
                return
            body = text.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-subrip; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename="badminton-rallies.srt"')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        static = {'/': ('index.html', 'text/html'), '/style.css': ('style.css', 'text/css'),
                  '/app.js': ('app.js', 'text/javascript')}
        if route in static:
            name, mime = static[route]
            self.send_file(WEB / name, mime + '; charset=utf-8', head)
        else:
            self.send_error(404)

    def do_GET(self):
        self.get()

    def do_HEAD(self):
        self.get(head=True)

    def do_POST(self):
        try:
            if self.path == '/api/highlight/upload':
                length = int(self.headers.get('Content-Length', 0))
                name = unquote(self.headers.get('X-Video-Name', ''))
                self.project.highlight.receive_upload(name, self.rfile, length)
                self.respond_json(self.project.snapshot())
                return
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('仅接受 JSON 请求')
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 1024 * 1024:
                raise ValueError('无效的请求长度')
            value = json.loads(self.rfile.read(length))
            actions = {'/api/source': lambda: self.project.start(value['path']),
                       '/api/detect': lambda: self.project.redetect(value),
                       '/api/compare': lambda: self.project.compare(value),
                       '/api/review': lambda: self.project.review_clip(value['index']),
                       '/api/edits': lambda: self.project.edit(value['clips']),
                       '/api/boundary': lambda: self.project.edit_boundary(value['index'], value['start'], value['end']),
                       '/api/subtitles/generate': lambda: self.project.start_subtitles(value['language'], value.get('profile', 'distant')),
                       '/api/subtitles/save': lambda: self.project.edit_subtitles(value['cues']),
                       '/api/highlight/analyze': lambda: self.project.highlight.start(value['filename'], value.get('force', False)),
                       '/api/highlight/analyze-path': lambda: self.project.highlight.start_path(value['path'], value.get('force', False)),
                       '/api/highlight/save': lambda: self.project.highlight.edit(value['events']),
                       '/api/highlight/render': lambda: self.project.highlight.start_render(),
                       '/api/export': lambda: self.project.start_export(value['clips'], value.get('subtitle_mode', 'none'))}
            action = actions.get(self.path)
            if action is None:
                self.send_error(404)
                return
            notice = action()
            result = self.project.snapshot()
            if self.path == '/api/review':
                result['review'] = notice
            elif notice:
                result['notice'] = notice
            self.respond_json(result)
        except (KeyError, TypeError, ValueError, OSError) as error:
            self.respond_json({'error': str(error)}, 400)


def main():
    parser = argparse.ArgumentParser(description='本地羽毛球回合剪辑器')
    parser.add_argument('source', nargs='?', default=str(DEFAULT_SOURCE) if DEFAULT_SOURCE.is_file() else None)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--closeups-only', action='store_true', help='启动工作台时只使用集锦特写模块')
    args = parser.parse_args()
    for binary in ('ffmpeg', 'ffprobe'):
        if not shutil.which(binary):
            parser.error(f'未找到 {binary}，请先执行 brew install ffmpeg')
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    if args.source and not args.closeups_only:
        Handler.project.start(args.source)
    url = f'http://127.0.0.1:{server.server_port}/'
    print(f'羽毛球回合剪辑器 · {url}', flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
