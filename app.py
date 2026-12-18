"""Launch the local badminton rally editor."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import shutil
import threading
import webbrowser

import detector
import media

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


class Project:
    def __init__(self):
        self.lock = threading.RLock()
        self.info = None
        self.folder = None
        self.features = None
        self.clips = []
        self.params = DEFAULT_PARAMS.copy()
        self.job = {'status': 'idle', 'progress': 0, 'message': '请选择原视频'}
        self.output = None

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
                    'output': str(self.output) if self.output else None}

    def start(self, source):
        with self.lock:
            if self.job['status'] == 'running':
                raise ValueError('请等待当前任务结束')
            self.info = self.folder = self.features = self.output = None
            self.clips = []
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
            else:
                features = detector.extract(preview, info['duration'], info['has_audio'],
                                            lambda value: self.update(.45 + value * .54, '正在分析球场运动与击球声'))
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
                self.job = {'status': 'ready', 'progress': 1, 'message': '可以预览、复核和导出片段'}
        except Exception as error:
            self.fail(error)

    def require_ready(self):
        if self.job['status'] == 'running' or not self.features:
            raise ValueError('视频尚未完成分析')

    def save(self):
        media.atomic_json(self.folder / 'edits.json', {'clips': self.clips, 'params': self.params})

    def redetect(self, params):
        with self.lock:
            self.require_ready()
            self.params = validated_params(params)
            self.clips = detector.detect(self.features, self.info['duration'], **self.params)
            self.save()
            self.output = None
            self.job = {'status': 'ready', 'progress': 1, 'message': '已重新生成候选片段'}

    def edit(self, clips):
        with self.lock:
            self.require_ready()
            self.clips = validated_clips(clips, self.info['duration'])
            self.save()
            self.output = None

    def start_export(self, clips):
        with self.lock:
            self.edit(clips)
            if not self.clips:
                raise ValueError('请至少保留一个片段')
            self.job = {'status': 'running', 'progress': 0, 'message': '正在准备导出'}
            info, clips = self.info.copy(), [clip.copy() for clip in self.clips]
        threading.Thread(target=self.render, args=(info, clips), daemon=True).start()

    def render(self, info, clips):
        try:
            output = media.export_video(info, clips, self.update)
            with self.lock:
                self.output = output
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
            self.send_header('Content-Disposition', 'attachment; filename="badminton-rallies.mp4"')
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
            self.send_file(self.project.output, 'video/mp4', head, download=True)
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
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                raise ValueError('仅接受 JSON 请求')
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 1024 * 1024:
                raise ValueError('无效的请求长度')
            value = json.loads(self.rfile.read(length))
            actions = {'/api/source': lambda: self.project.start(value['path']),
                       '/api/detect': lambda: self.project.redetect(value),
                       '/api/edits': lambda: self.project.edit(value['clips']),
                       '/api/export': lambda: self.project.start_export(value['clips'])}
            action = actions.get(self.path)
            if action is None:
                self.send_error(404)
                return
            action()
            self.respond_json(self.project.snapshot())
        except (KeyError, TypeError, ValueError, OSError) as error:
            self.respond_json({'error': str(error)}, 400)


def main():
    parser = argparse.ArgumentParser(description='本地羽毛球回合剪辑器')
    parser.add_argument('source', nargs='?', default=str(DEFAULT_SOURCE) if DEFAULT_SOURCE.is_file() else None)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    for binary in ('ffmpeg', 'ffprobe'):
        if not shutil.which(binary):
            parser.error(f'未找到 {binary}，请先执行 brew install ffmpeg')
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    if args.source:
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
