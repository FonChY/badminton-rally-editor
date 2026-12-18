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

import subtitles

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
            'audio_codecs': [s.get('codec_name', '') for s in info['streams'] if s['codec_type'] == 'audio'],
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


def video_binary(info):
    # A rotated HDR file cannot use the fixed-orientation VideoToolbox scale
    # path. The full Homebrew build includes the zscale fallback when installed.
    if info['transfer'] in ('arib-std-b67', 'smpte2084') and info['rotation'] % 360:
        binary = subtitles.burn_encoder()
        if binary and 'zscale' in command_output([binary, '-hide_banner', '-filters']):
            return binary
    return 'ffmpeg'


def pipeline(info, preview, binary='ffmpeg'):
    hdr = info['transfer'] in ('arib-std-b67', 'smpte2084')
    width, height = info['width'], info['height']
    ratio = min(960 / width, 540 / height, 1) if preview else 1
    width, height = max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)
    filters = ['scale=' + str(width) + ':' + str(height), 'format=yuv420p']
    decode = []
    encoder = ['-c:v', 'libx264', '-preset', 'fast', '-crf', '24' if preview else '19']
    capabilities = command_output([binary, '-hide_banner', '-filters'])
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
    elif sys.platform == 'darwin' and 'h264_videotoolbox' in command_output([binary, '-hide_banner', '-encoders']):
        encoder = ['-c:v', 'h264_videotoolbox', '-b:v', '1600k' if preview else '12M', '-allow_sw', '1']
    output = ['-vf', ','.join(filters), *encoder, '-pix_fmt', 'yuv420p',
              '-c:a', 'aac', '-b:a', '128k' if preview else '192k', '-ar', '48000', '-ac', '2',
              '-map_metadata', '-1', '-map_chapters', '-1']
    if hdr:
        output += ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709']
    return decode, output


def ffmpeg(command, duration=None, progress=lambda *_: None, *, binary='ffmpeg', cwd=None):
    with tempfile.TemporaryFile(mode='w+') as errors:
        with subprocess.Popen([binary, '-hide_banner', '-nostdin', '-v', 'error', '-y',
                               '-progress', 'pipe:1', '-nostats', *command],
                              stdout=subprocess.PIPE, stderr=errors, text=True, cwd=cwd) as process:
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
    binary = video_binary(info)
    decode, output = pipeline(info, preview=True, binary=binary)
    try:
        ffmpeg([*decode, '-i', info['path'], *maps(info), *output, '-movflags', '+faststart', str(pending)],
               info['duration'], progress, binary=binary)
        pending.replace(preview)
    finally:
        pending.unlink(missing_ok=True)
    return preview


def export_video(info, clips, progress, cues=None, subtitle_mode='none', language='zh'):
    EXPORTS.mkdir(exist_ok=True)
    duration = sum(c['end'] - c['start'] for c in clips)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    output_path = EXPORTS / f'{Path(info["name"]).stem}_rallies_{stamp}.mp4'
    include_subtitles = cues is not None and subtitle_mode != 'none'
    binary = subtitles.burn_encoder() if include_subtitles and subtitle_mode == 'hard' else 'ffmpeg'
    if not binary:
        raise ValueError('硬字幕需要带 libass 的 FFmpeg，请安装 ffmpeg-full 或选择可开关字幕')
    decode, output = pipeline(info, preview=False, binary=binary)
    with tempfile.TemporaryDirectory(prefix='render-', dir=EXPORTS) as directory:
        working = Path(directory)
        rendered = 0.0
        files = []
        rendered_durations = []
        for index, clip in enumerate(clips):
            length = clip['end'] - clip['start']
            name = f'clip-{index:04d}.mp4'
            clip_output = output.copy()
            if include_subtitles and subtitle_mode == 'hard':
                lines = subtitles.remap(cues, [clip])
                if lines:
                    subtitle_name = f'clip-{index:04d}.srt'
                    (working / subtitle_name).write_text(subtitles.srt_text(lines), encoding='utf-8')
                    font = 'Hiragino Sans GB' if sys.platform == 'darwin' else 'sans-serif'
                    style = f'FontName={font},FontSize=18,Outline=2,Shadow=0,Alignment=2,MarginV=15'
                    clip_output[1] += f",subtitles={subtitle_name}:force_style='{style}'"
            ffmpeg([*decode, '-ss', f'{clip["start"]:.3f}', '-i', info['path'],
                    '-t', f'{length:.3f}', *maps(info), *clip_output, '-r', info['fps'], str(working / name)],
                   length, lambda proportion: progress(min(.97, (rendered + length * proportion) / duration * .97),
                                                       f'正在导出片段 {index + 1}/{len(clips)}'),
                   binary=binary, cwd=working)
            rendered += length
            files.append(f"file '{name}'")
            rendered_durations.append(float(command_output(['ffprobe', '-v', 'error', '-show_entries',
                'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(working / name)])))
        manifest = working / 'clips.txt'
        manifest.write_text('\n'.join(files) + '\n')
        progress(.98, '正在拼接片段')
        concat = ['-f', 'concat', '-safe', '0', '-i', str(manifest)]
        if include_subtitles:
            mapped = subtitles.remap(cues, clips, rendered_durations)
            srt = working / 'captions.srt'
            srt.write_text(subtitles.srt_text(mapped), encoding='utf-8')
            if mapped and subtitle_mode == 'soft':
                lang = {'zh': 'zho', 'en': 'eng'}.get(language, 'und')
                concat += ['-i', str(srt), '-map', '0:v:0', '-map', '0:a:0?', '-map', '1:0',
                           '-c', 'copy', '-c:s', 'mov_text', '-metadata:s:s:0', f'language={lang}',
                           '-disposition:s:0', 'default']
            else:
                concat += ['-c', 'copy']
        else:
            concat += ['-c', 'copy']
        ffmpeg([*concat, '-movflags', '+faststart', str(working / 'result.mp4')])
        shutil.move(working / 'result.mp4', output_path)
        if include_subtitles:
            shutil.move(srt, output_path.with_suffix('.srt'))
    # Record the exact concatenated time axis for later close-up analysis.
    output_cache = cache_for(probe(output_path))
    atomic_json(output_cache / 'rally-timeline.json', {'cuts': [round(sum(rendered_durations[:index]), 3)
                for index in range(1, len(rendered_durations))]})
    return output_path
