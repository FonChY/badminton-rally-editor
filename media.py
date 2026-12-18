"""FFmpeg input metadata, browser previews and frame-accurate clip export."""
from datetime import datetime
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / '.rally-data'
EXPORTS = ROOT / 'exports'


def probe(path):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError('请选择一个本地视频文件')
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                             '-of', 'json', str(path)], capture_output=True, text=True, check=True)
    info = json.loads(result.stdout)
    video = next((s for s in info['streams'] if s['codec_type'] == 'video' and
                  not s.get('disposition', {}).get('attached_pic')), None)
    if not video:
        raise ValueError('未找到视频画面')
    duration = float(video.get('duration') or info['format'].get('duration') or 0)
    if duration <= 0:
        raise ValueError('无法读取视频时长')
    rotation = next((i['rotation'] for i in video.get('side_data_list', []) if 'rotation' in i), 0)
    width, height = video['width'], video['height']
    if abs(rotation) % 180 == 90:
        width, height = height, width
    rate = video.get('r_frame_rate', '30/1')
    try:
        if not 0 < Fraction(rate) <= 120:
            rate = '30/1'
    except (ValueError, ZeroDivisionError):
        rate = '30/1'
    return {'path': str(path), 'name': path.name, 'duration': duration,
            'width': width, 'height': height, 'fps': rate,
            'video_index': video['index'], 'has_audio': any(s['codec_type'] == 'audio' for s in info['streams']),
            'transfer': video.get('color_transfer', ''), 'pix_fmt': video.get('pix_fmt', ''),
            'rotation': rotation}


def cache_for(info):
    path = Path(info['path'])
    stat = path.stat()
    identity = f'{path}:{stat.st_size}:{stat.st_mtime_ns}'
    folder = CACHE / hashlib.sha256(identity.encode()).hexdigest()[:16]
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def command_output(command):
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout


def pipeline(info, preview):
    hdr = info['transfer'] in ('arib-std-b67', 'smpte2084')
    width, height = info['width'], info['height']
    ratio = min(960 / width, 540 / height, 1) if preview else 1
    width, height = max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)
    filters = ['scale=' + str(width) + ':' + str(height), 'format=yuv420p']
    decode = []
    encoder = ['-c:v', 'libx264', '-preset', 'fast', '-crf', '24' if preview else '19']
    capabilities = command_output(['ffmpeg', '-hide_banner', '-filters'])
    if hdr:
        if sys.platform == 'darwin' and 'scale_vt' in capabilities and info['rotation'] % 360 == 0:
            decode = ['-hwaccel', 'videotoolbox', '-hwaccel_output_format', 'videotoolbox_vld']
            download_format = 'p010le' if '10' in info['pix_fmt'] else 'nv12'
            filters = [f'scale_vt=w={width}:h={height}:color_primaries=bt709:color_transfer=bt709:color_matrix=bt709',
                       'hwdownload', f'format={download_format}', 'format=yuv420p']
            encoder = ['-c:v', 'h264_videotoolbox', '-b:v', '1600k' if preview else '12M', '-allow_sw', '1']
        elif 'zscale' in capabilities:
            filters = ['zscale=t=linear:npl=100', 'format=gbrpf32le', 'zscale=p=bt709',
                       'tonemap=tonemap=hable:desat=2', 'zscale=t=bt709:m=bt709:r=tv',
                       f'scale={width}:{height}', 'format=yuv420p']
        else:
            raise RuntimeError('当前 FFmpeg 缺少 HDR 转 SDR 滤镜（scale_vt 或 zscale）')
    elif sys.platform == 'darwin' and 'h264_videotoolbox' in command_output(['ffmpeg', '-hide_banner', '-encoders']):
        encoder = ['-c:v', 'h264_videotoolbox', '-b:v', '1600k' if preview else '12M', '-allow_sw', '1']
    output = ['-vf', ','.join(filters), *encoder, '-pix_fmt', 'yuv420p',
              '-c:a', 'aac', '-b:a', '128k' if preview else '192k', '-ar', '48000', '-ac', '2',
              '-map_metadata', '-1', '-map_chapters', '-1']
    if hdr:
        output += ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709']
    return decode, output


def ffmpeg(command, duration=None, progress=lambda *_: None):
    with tempfile.TemporaryFile(mode='w+') as errors:
        with subprocess.Popen(['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-y',
                               '-progress', 'pipe:1', '-nostats', *command],
                              stdout=subprocess.PIPE, stderr=errors, text=True) as process:
            for line in process.stdout:
                if duration and line.startswith('out_time_us='):
                    try:
                        progress(min(.99, max(0, int(line.strip().split('=')[1]) / 1e6 / duration)))
                    except ValueError:
                        continue
            if process.wait():
                errors.seek(0)
                raise RuntimeError(errors.read().strip() or 'FFmpeg 处理失败')
    progress(1)


def maps(info):
    return ['-map', f'0:{info["video_index"]}', '-map', '0:a:0?']


def preview_video(info, folder, progress):
    preview = folder / 'preview.mp4'
    if preview.is_file():
        return preview
    pending = folder / 'preview-working.mp4'
    decode, output = pipeline(info, preview=True)
    try:
        ffmpeg([*decode, '-i', info['path'], *maps(info), *output, '-movflags', '+faststart', str(pending)],
               info['duration'], progress)
        pending.replace(preview)
    finally:
        pending.unlink(missing_ok=True)
    return preview


def export_video(info, clips, progress):
    EXPORTS.mkdir(exist_ok=True)
    duration = sum(c['end'] - c['start'] for c in clips)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    output_path = EXPORTS / f'{Path(info["name"]).stem}_rallies_{stamp}.mp4'
    decode, output = pipeline(info, preview=False)
    with tempfile.TemporaryDirectory(prefix='render-', dir=EXPORTS) as directory:
        working = Path(directory)
        rendered = 0.0
        files = []
        for index, clip in enumerate(clips):
            length = clip['end'] - clip['start']
            name = f'clip-{index:04d}.mp4'
            ffmpeg([*decode, '-ss', f'{clip["start"]:.3f}', '-i', info['path'],
                    '-t', f'{length:.3f}', *maps(info), *output, '-r', info['fps'], str(working / name)],
                   length, lambda proportion: progress(min(.97, (rendered + length * proportion) / duration * .97),
                                                       f'正在导出片段 {index + 1}/{len(clips)}'))
            rendered += length
            files.append(f"file '{name}'")
        manifest = working / 'clips.txt'
        manifest.write_text('\n'.join(files) + '\n')
        progress(.98, '正在拼接片段')
        ffmpeg(['-f', 'concat', '-safe', '0', '-i', str(manifest), '-c', 'copy', '-movflags', '+faststart',
                str(working / 'result.mp4')])
        shutil.move(working / 'result.mp4', output_path)
    return output_path
