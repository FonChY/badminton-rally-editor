"""Offline speech recognition and subtitle time mapping for the rally editor."""
from collections import deque
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.request

MODEL = ('ggerganov/whisper.cpp', 'ggml-large-v3-turbo-q5_0.bin', 574041195,
         '394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2')
VAD = ('ggml-org/whisper-vad', 'ggml-silero-v6.2.0.bin', 885098,
       '2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987')
LANGUAGES = {'zh': '中文', 'auto': '自动检测', 'en': '英语'}
PROFILES = {'standard': '标准人声', 'distant': '场馆远处人声'}


def language_code(language):
    if language not in LANGUAGES:
        raise ValueError('请选择有效的字幕语言')
    return language


def profile_code(profile):
    if profile not in PROFILES:
        raise ValueError('请选择有效的字幕识别模式')
    return profile


def validate_cues(raw, duration):
    if not isinstance(raw, list):
        raise ValueError('字幕必须为列表')
    cues = []
    for cue in raw:
        start, end = round(float(cue['start']), 3), round(float(cue['end']), 3)
        if not isinstance(cue['text'], str):
            raise ValueError('字幕文字格式不正确')
        text = '\n'.join(line.strip() for line in cue['text'].splitlines() if line.strip())
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= duration + .001):
            raise ValueError('字幕时间超出原视频范围，或结束时间小于开始时间')
        end = round(min(end, duration), 3)
        if end <= start:
            raise ValueError('字幕结束时间必须晚于开始时间')
        if not text or len(text) > 500:
            raise ValueError('请填写字幕文字，每条最多 500 字')
        cues.append({'start': start, 'end': end, 'text': text})
    cues.sort(key=lambda cue: cue['start'])
    if any(right['start'] < left['end'] for left, right in zip(cues, cues[1:])):
        raise ValueError('字幕时间存在重叠，请调整相邻字幕')
    return cues


def ensure_model(directory, spec, progress):
    repository, filename, size, expected_hash = spec
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if path.is_file() and path.stat().st_size == size:
        progress(1)
        return path
    url = f'https://huggingface.co/{repository}/resolve/main/{filename}?download=true'
    digest = hashlib.sha256()
    received = 0
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=filename + '.', delete=False) as output:
            temporary = Path(output.name)
            request = urllib.request.Request(url, headers={'User-Agent': 'badminton-rally-editor'})
            with urllib.request.urlopen(request, timeout=60) as stream:
                while block := stream.read(1024 * 1024):
                    output.write(block)
                    digest.update(block)
                    received += len(block)
                    progress(min(received / size, .99))
        if received != size or digest.hexdigest() != expected_hash:
            raise RuntimeError('下载的语音模型校验失败，请重新生成字幕')
        temporary.replace(path)
    except OSError as error:
        raise RuntimeError(f'语音模型下载失败，请检查网络后重试：{error}') from error
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    progress(1)
    return path


def transcribe(info, model_directory, language, progress, profile='standard'):
    """Recognize the original audio once, preserving source-video timecodes."""
    language_code(language)
    profile_code(profile)
    executable = shutil.which('whisper-cli')
    if not executable:
        raise RuntimeError('未安装 whisper-cli，请先执行 brew install whisper.cpp')
    if not info['has_audio']:
        raise ValueError('原视频没有音轨，无法自动识别字幕')
    model = ensure_model(model_directory, MODEL, lambda value: progress(value * .25, '正在准备本地语音模型'))
    vad = ensure_model(model_directory, VAD, lambda value: progress(.25 + value * .05, '正在准备人声检测模型'))
    with tempfile.TemporaryDirectory(prefix='rally-transcribe-') as directory:
        audio = Path(directory) / 'audio.wav'
        output = Path(directory) / 'speech'
        progress(.30, '正在提取原视频音轨')
        audio_filters = 'aresample=async=1:first_pts=0,highpass=f=80'
        vad_options = ['-vt', '0.45', '-vspd', '180', '-vsd', '250', '-vp', '150']
        if profile == 'distant':
            audio_filters += ',lowpass=f=5000,dynaudnorm=f=500:g=15:p=0.75:m=15'
            vad_options = ['-vt', '0.25', '-vspd', '120', '-vsd', '300', '-vp', '200']
        extracted = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-y',
                                    '-i', info['path'], '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000',
                                    '-af', audio_filters,
                                    '-c:a', 'pcm_s16le', str(audio)], capture_output=True, text=True)
        if extracted.returncode:
            raise RuntimeError(extracted.stderr.strip() or '提取音轨失败')
        progress(.35, '正在本地识别人声与字幕')
        arguments = [executable, '-m', str(model), '-f', str(audio), '-l', language,
                     '--vad', '-vm', str(vad), *vad_options,
                     '-sns', '-oj', '-of', str(output), '-pp']
        recent = deque(maxlen=12)
        with subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors='replace') as process:
            for line in process.stdout:
                recent.append(line.strip())
                match = re.search(r'progress\s*=\s*(\d+)%', line)
                if match:
                    progress(.35 + min(int(match[1]), 100) / 100 * .62, '正在本地识别人声与字幕')
            if process.wait():
                raise RuntimeError('本地语音识别失败：' + '\n'.join(recent))
        result_path = output.with_suffix('.json')
        # When VAD finds no speech, some whisper-cli versions produce no output.
        if not result_path.exists():
            if any('no speech' in line.lower() or 'no segments' in line.lower() for line in recent):
                return []
            raise RuntimeError('语音识别没有生成结果，请重试')
        result = json.loads(result_path.read_text(encoding='utf-8'))
        return parse_segments(result.get('transcription', []), info['duration'])


def parse_segments(segments, duration):
    cues = []
    for segment in segments:
        text = segment['text'].strip()
        if not text or re.fullmatch(r'\s*[\[（(【].*[\]）)】]\s*', text):
            continue
        start = max(0, segment['offsets']['from'] / 1000, cues[-1]['end'] if cues else 0)
        end = min(duration, segment['offsets']['to'] / 1000)
        if end - start >= .08:
            cues.append({'start': start, 'end': end, 'text': text})
    return validate_cues(cues, duration)


def remap(cues, clips, rendered_durations=None):
    """Intersect source cues with retained clips and shift them onto the output timeline."""
    mapped = []
    offset = 0.0
    for index, clip in enumerate(clips):
        length = clip['end'] - clip['start']
        rendered_length = rendered_durations[index] if rendered_durations is not None else length
        for cue in cues:
            start = max(cue['start'], clip['start']) - clip['start']
            end = min(cue['end'] - clip['start'], length, rendered_length)
            if end - start >= .08:
                mapped.append({'start': offset + start, 'end': offset + end, 'text': cue['text']})
        offset += rendered_length
    return mapped


def srt_timestamp(seconds):
    hours, remaining = divmod(round(seconds * 1000), 3600000)
    minutes, remaining = divmod(remaining, 60000)
    seconds, millis = divmod(remaining, 1000)
    return f'{hours:02}:{minutes:02}:{seconds:02},{millis:03}'


def srt_text(cues):
    return '\n\n'.join(f'{index}\n{srt_timestamp(cue["start"])} --> {srt_timestamp(cue["end"])}\n{cue["text"]}'
                       for index, cue in enumerate(cues, 1)) + ('\n' if cues else '')


@lru_cache(maxsize=1)
def burn_encoder():
    """Locate a build with libass without replacing the user's regular FFmpeg."""
    candidates = [shutil.which('ffmpeg'), '/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg',
                  '/usr/local/opt/ffmpeg-full/bin/ffmpeg']
    for binary in candidates:
        if not binary or not Path(binary).is_file():
            continue
        result = subprocess.run([binary, '-hide_banner', '-filters'], capture_output=True, text=True)
        if re.search(r'^\s*\S+\s+subtitles\s', result.stdout, re.MULTILINE):
            return binary
    return None
