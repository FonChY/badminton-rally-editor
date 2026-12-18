'use strict';
const $ = id => document.getElementById(id);
const video = $('video');
let state = {source: null, clips: [], params: {}, job: {}, preview: false};
let selected = -1;
let previewKey = '';
let playback = null;
let requesting = false;
let polling = true;
let toastTimer;
let comparing = false;
let subtitleKey = '';
let subtitleSource = '';
let generatedSubtitles = false;
let hadSubtitleCues = false;
let draftSubtitles = [];
const subtitleTrack = video.addTextTrack('subtitles', '语音字幕', 'zh');

function time(seconds, precision = false) {
  const value = Math.max(0, Number(seconds) || 0);
  const rounded = precision ? Math.round(value * 10) / 10 : Math.floor(value);
  const minutes = Math.floor(rounded / 60);
  const rest = rounded - minutes * 60;
  return String(minutes).padStart(2, '0') + ':' + (precision ? rest.toFixed(1).padStart(4, '0') : String(Math.floor(rest)).padStart(2, '0'));
}
function duration() { return state.source?.duration || 0; }
function activeClip() { return state.clips[selected]; }
function isBusy() { return requesting || state.job.status === 'running'; }
function ready() { return state.analyzed && state.preview && ['ready', 'error'].includes(state.job.status); }
function toast(message) {
  $('toast').textContent = message;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 4200);
}
async function request(route, payload) {
  const response = await fetch(route, payload ? {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
  } : {cache: 'no-store'});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '请求失败');
  return result;
}
async function perform(route, payload, preferredSelection = selected) {
  if (isBusy()) return;
  requesting = true;
  updateControls();
  try {
    const result = await request(route, payload);
    if (route === '/api/subtitles/save' || route === '/api/subtitles/generate') subtitleKey = '';
    selected = preferredSelection;
    applyState(result);
    if (result.notice) toast(result.notice);
    polling = result.job.status === 'running';
  } catch (error) { toast(error.message); }
  finally { requesting = false; updateControls(); }
}
function applyState(next) {
  const changedSource = next.source?.path !== state.source?.path;
  const firstClips = !state.clips.length && next.clips.length > 0;
  state = next;
  if (changedSource) {
    selected = -1;
    playback = null;
    comparing = false;
    if (state.source) $('source').value = state.source.path;
  }
  if (state.source) {
    $('filename').textContent = state.source.name;
    $('video-info').textContent = `${state.source.width} × ${state.source.height}  ·  ${time(duration())}`;
  } else {
    $('filename').textContent = '选择视频开始';
    $('video-info').textContent = '';
  }
  const key = state.preview && state.source ? state.source.path : '';
  if (key !== previewKey) {
    previewKey = key;
    video.pause();
    if (key) video.src = '/preview?source=' + encodeURIComponent(key);
    else { video.removeAttribute('src'); video.load(); }
  }
  $('empty-video').hidden = !!key;
  if (!requesting || changedSource) {
    $('sensitivity').value = Math.round((state.params.sensitivity ?? .75) * 100);
    $('pre').value = state.params.pre ?? 1.25;
    $('post').value = state.params.post ?? 1;
  }
  $('sensitivity-value').textContent = $('sensitivity').value + '%';
  if (state.clips.length) selected = Math.min(Math.max(selected, 0), state.clips.length - 1);
  else selected = -1;
  render();
  if (firstClips && video.readyState > 0) seek(activeClip().start);
}
function updateControls() {
  const busy = isBusy();
  const available = ready() && !busy;
  $('import').disabled = busy;
  $('source').disabled = busy;
  ['sensitivity', 'pre', 'post'].forEach(id => { $(id).disabled = busy; });
  ['redetect', 'compare', 'add'].forEach(id => { $(id).disabled = !available; });
  ['export', 'play-all', 'play-clip', 'previous', 'next', 'delete', 'apply', 'set-start', 'set-end', 'start', 'end', 'review'].forEach(id => {
    $(id).disabled = !available || !state.clips.length;
  });
  $('previous').disabled ||= selected <= 0;
  $('next').disabled ||= selected >= state.clips.length - 1;
  $('save-status').textContent = requesting ? '正在保存…' : '编辑记录自动保存';
  drawReview();
  updateSubtitleControls();
}
function render() {
  const job = state.job;
  $('status-dot').className = job.status || '';
  $('status-message').textContent = job.message || '正在连接工作台…';
  $('status-message').classList.toggle('error', job.status === 'error');
  $('progress-wrap').hidden = job.status !== 'running';
  $('progress').value = job.progress || 0;
  $('progress-label').textContent = Math.round((job.progress || 0) * 100) + '%';
  $('output-box').hidden = !state.output;
  $('output-path').textContent = state.output || '';
  $('download-export-srt').hidden = !state.output_subtitle;
  const kept = state.clips.reduce((sum, clip) => sum + clip.end - clip.start, 0);
  $('total').textContent = duration() ? time(duration()) : '—';
  $('kept-time').textContent = duration() ? time(kept) : '—';
  $('cut-time').textContent = duration() ? time(Math.max(0, duration() - kept)) : '—';
  $('clip-count').textContent = state.clips.length;
  $('list-count').textContent = state.clips.length + ' 个';
  $('comparison').hidden = !comparing;
  $('auto-legend').hidden = !comparing;
  $('auto-track').hidden = !comparing;
  $('timeline').classList.toggle('comparing', comparing);
  if (comparing && state.comparison) {
    const c = state.comparison;
    $('auto-summary').textContent = `新版 ${state.automatic.length} 段 · ${time(c.automatic_length, true)}`;
    $('compare-summary').textContent = `自动多选 ${c.automatic_only.toFixed(1)} 秒 · 自动漏选 ${c.current_only.toFixed(1)} 秒 · 区间重合 ${Math.round(c.iou * 100)}%`;
  }
  drawTimeline();
  drawList();
  drawEdit();
  drawSubtitlePanel();
  updateControls();
  updatePlayhead();
}
function drawTimeline() {
  const track = $('track');
  const ticks = $('ticks');
  const autoTrack = $('auto-track');
  autoTrack.replaceChildren();
  track.replaceChildren();
  ticks.replaceChildren();
  const total = duration();
  $('timeline').setAttribute('aria-valuemax', total);
  if (!total) return;
  for (let index = 0; index <= 6; index++) {
    const tick = document.createElement('span');
    tick.className = 'tick';
    tick.style.left = `${index / 6 * 100}%`;
    tick.textContent = time(total * index / 6);
    ticks.append(tick);
  }
  state.clips.forEach((clip, index) => {
    const segment = document.createElement('div');
    segment.className = 'segment' + (selected === index ? ' selected' : '');
    segment.style.left = `${clip.start / total * 100}%`;
    segment.style.width = `${(clip.end - clip.start) / total * 100}%`;
    segment.title = `片段 ${index + 1} · ${time(clip.start, true)} – ${time(clip.end, true)}`;
    segment.addEventListener('click', event => {
      event.stopPropagation();
      select(index, true);
    });
    track.append(segment);
  });
  if (comparing) {
    state.automatic.forEach((clip, index) => {
      const segment = document.createElement('div');
      segment.className = 'auto-segment';
      segment.style.left = `${clip.start / total * 100}%`;
      segment.style.width = `${(clip.end - clip.start) / total * 100}%`;
      segment.title = `自动候选 ${index + 1} · ${time(clip.start, true)} – ${time(clip.end, true)}`;
      segment.addEventListener('click', event => {
        event.stopPropagation();
        playback = null;
        video.pause();
        seek(clip.start);
      });
      autoTrack.append(segment);
    });
  }
}
function drawList() {
  const list = $('clip-list');
  const oldScroll = list.scrollTop;
  list.replaceChildren();
  if (!state.clips.length) {
    const empty = document.createElement('div');
    empty.className = 'empty-list';
    empty.textContent = ready() ? '暂无保留片段，可从时间轴手动添加。' : '识别完成后，候选片段会显示在此处。';
    list.append(empty);
    return;
  }
  state.clips.forEach((clip, index) => {
    const row = document.createElement('button');
    row.className = 'clip-row' + (selected === index ? ' selected' : '');
    row.dataset.index = index;
    row.title = `定位到片段 ${index + 1}`;
    const number = document.createElement('span');
    const range = document.createElement('span');
    const length = document.createElement('span');
    number.className = 'clip-number'; number.textContent = String(index + 1).padStart(2, '0');
    range.className = 'clip-range'; range.textContent = `${time(clip.start, true)} – ${time(clip.end, true)}`;
    length.className = 'clip-duration' + (clip.end - clip.start >= 16 ? ' long-clip' : ''); length.textContent = `${(clip.end - clip.start).toFixed(1)}s`;
    row.append(number, range, length);
    row.addEventListener('click', () => select(index, true));
    list.append(row);
  });
  list.scrollTop = oldScroll;
}
function drawEdit() {
  const clip = activeClip();
  $('clip-edit').hidden = !clip;
  if (!clip) { $('review-box').hidden = true; return; }
  $('selected-title').textContent = `编辑片段 ${String(selected + 1).padStart(2, '0')}`;
  $('start').value = clip.start.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  $('end').value = clip.end.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  $('start').max = duration();
  $('end').max = duration();
  drawReview();
}
function drawReview() {
  const result = state.review;
  const visible = result && result.index === selected && activeClip() &&
    result.original.start === activeClip().start && result.original.end === activeClip().end;
  $('review-box').hidden = !visible;
  if (!visible) return;
  $('review-message').textContent = result.message;
  const signals = result.signals;
  $('review-signals').textContent = signals ? `快速移动 ${signals.fast_seconds} 秒 · 双侧运动 ${signals.two_side_seconds} 秒 · 疑似走位/静止 ${signals.recovery_seconds} 秒` : '';
  const gaps = $('review-gaps');
  gaps.replaceChildren();
  result.gaps.forEach(gap => {
    const button = document.createElement('button');
    button.className = 'review-gap';
    button.textContent = `检查 ${time(gap.start, true)} – ${time(gap.end, true)}`;
    button.title = gap.reason;
    button.addEventListener('click', () => { playback = null; video.pause(); seek(gap.start); });
    gaps.append(button);
  });
  $('review-clips').textContent = '建议保留 ' + result.clips.map(clip => `${time(clip.start, true)}–${time(clip.end, true)}`).join('、');
  $('apply-review').disabled = isBusy() || JSON.stringify(result.clips) === JSON.stringify([activeClip()]);
}
function subtitleDirty() {
  return JSON.stringify(draftSubtitles) !== JSON.stringify(state.subtitles ?? []);
}
function updateSubtitleControls() {
  const available = ready() && !isBusy();
  const generated = state.subtitles != null;
  const dirty = subtitleDirty();
  $('generate-subtitles').disabled = !available || !state.source?.has_audio;
  $('subtitle-language').disabled = !available;
  $('subtitle-profile').disabled = !available;
  $('subtitle-mode').disabled = !available || !generated;
  $('subtitle-mode').querySelector('[value="hard"]').disabled = !state.subtitle_burn_available;
  $('show-subtitles').disabled = !generated;
  $('save-subtitles').disabled = !available || !dirty;
  $('add-subtitle').disabled = !available;
  $('download-srt').hidden = !generated;
  $('download-srt').setAttribute('aria-disabled', String(dirty || !state.clips.length));
  $('subtitle-list').querySelectorAll('input,textarea,button').forEach(control => { control.disabled = !available; });
  if (dirty) $('subtitle-detail').textContent = '有未保存的字幕修改，保存后可预览及导出。';
  else if (generated) {
    const kept = state.subtitles.filter(cue => state.clips.some(clip => Math.min(cue.end, clip.end) - Math.max(cue.start, clip.start) >= .08)).length;
    $('subtitle-detail').textContent = state.subtitles.length ? `原片 ${state.subtitles.length} 条 · 保留片段内 ${kept} 条。导出时自动换算至剪辑后的时间轴。` : '本次没有识别到足够清晰的人声，可切换音频环境重试，也可以手动添加字幕。';
  } else if (state.source && !state.source.has_audio) {
    $('subtitle-detail').textContent = '原视频没有音轨，可以手动添加字幕。';
  } else {
    $('subtitle-detail').textContent = '本地识别比赛现场人声，首次使用自动下载模型。';
  }
}
function syncSubtitlePreview() {
  while (subtitleTrack.cues?.length) subtitleTrack.removeCue(subtitleTrack.cues[0]);
  for (const cue of state.subtitles ?? []) {
    const text = cue.text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
    subtitleTrack.addCue(new VTTCue(cue.start, cue.end, text));
  }
  subtitleTrack.mode = $('show-subtitles').checked && state.subtitles?.length ? 'showing' : 'hidden';
}
function drawSubtitlePanel() {
  const source = state.source?.path || '';
  const generated = state.subtitles != null;
  const key = JSON.stringify([source, state.subtitles, state.subtitle_language, state.subtitle_profile]);
  if (key !== subtitleKey) {
    if (source !== subtitleSource || (!generatedSubtitles && generated) || (!hadSubtitleCues && state.subtitles?.length)) {
      $('subtitle-mode').value = state.subtitles?.length ? (state.subtitle_burn_available ? 'hard' : 'soft') : 'none';
      $('subtitle-language').value = state.subtitle_language || 'zh';
      $('subtitle-profile').value = state.subtitle_profile || 'distant';
    }
    subtitleKey = key;
    subtitleSource = source;
    generatedSubtitles = generated;
    hadSubtitleCues = !!state.subtitles?.length;
    draftSubtitles = (state.subtitles ?? []).map(cue => ({...cue}));
    drawSubtitleRows();
    syncSubtitlePreview();
  }
  if ($('subtitle-mode').value === 'hard' && !state.subtitle_burn_available) $('subtitle-mode').value = 'soft';
  $('generate-subtitles').textContent = generated ? '重新识别字幕' : '生成语音字幕';
  $('subtitle-count').textContent = generated ? `${state.subtitles.length} 条` : '未生成';
}
function drawSubtitleRows() {
  const list = $('subtitle-list');
  list.replaceChildren();
  list.hidden = !draftSubtitles.length;
  draftSubtitles.forEach((cue, index) => {
    const row = document.createElement('div');
    row.className = 'subtitle-row';
    for (const [name, field] of [['开始（秒）', 'start'], ['结束（秒）', 'end']]) {
      const label = document.createElement('label');
      label.textContent = name;
      const input = document.createElement('input');
      input.type = 'number'; input.min = '0'; input.max = duration(); input.step = '.001';
      input.value = Number.isFinite(cue[field]) ? cue[field] : '';
      input.addEventListener('input', () => { cue[field] = input.valueAsNumber; updateSubtitleControls(); });
      label.append(input); row.append(label);
    }
    const label = document.createElement('label'); label.className = 'subtitle-text'; label.textContent = '字幕文字';
    const input = document.createElement('textarea');
    input.rows = 1; input.maxLength = 500; input.value = cue.text;
    input.addEventListener('input', () => { cue.text = input.value; updateSubtitleControls(); });
    label.append(input); row.append(label);
    const jump = document.createElement('button'); jump.textContent = '定位';
    jump.addEventListener('click', () => { playback = null; video.pause(); seek(cue.start); });
    const remove = document.createElement('button'); remove.textContent = '删除';
    remove.addEventListener('click', () => { draftSubtitles.splice(index, 1); drawSubtitleRows(); updateSubtitleControls(); });
    row.append(jump, remove); list.append(row);
  });
}
function seek(value) {
  if (!previewKey) return;
  video.currentTime = Math.min(Math.max(0, value), duration());
  updatePlayhead();
}
function select(index, jump) {
  if (index < 0 || index >= state.clips.length) return;
  selected = index;
  if (jump) {
    playback = null;
    video.pause();
    seek(activeClip().start);
  }
  drawTimeline(); drawList(); drawEdit(); updateControls();
  const list = $('clip-list');
  const row = list.querySelector('.selected');
  if (row) {
    const bounds = list.getBoundingClientRect();
    const item = row.getBoundingClientRect();
    if (item.bottom > bounds.bottom) list.scrollTop += item.bottom - bounds.bottom;
    if (item.top < bounds.top) list.scrollTop -= bounds.top - item.top;
  }
}
function updatePlayhead() {
  const current = video.currentTime || 0;
  $('playhead').style.left = `${duration() ? Math.min(current / duration() * 100, 100) : 0}%`;
  $('play-time').textContent = `${time(current, true)} / ${time(duration(), true)}`;
  $('timeline').setAttribute('aria-valuenow', current.toFixed(2));
}
async function play(index, mode) {
  if (!state.clips[index]) return;
  select(index, false);
  playback = mode;
  seek(activeClip().start);
  try { await video.play(); } catch (error) { playback = null; toast('无法播放预览：' + error.message); }
}
video.addEventListener('timeupdate', () => {
  updatePlayhead();
  if (!playback || !activeClip() || video.currentTime < activeClip().end - .03) return;
  if (playback === 'all' && selected < state.clips.length - 1) play(selected + 1, 'all');
  else { playback = null; video.pause(); seek(activeClip().end); }
});
video.addEventListener('loadedmetadata', () => {
  if (activeClip()) seek(activeClip().start);
  else updatePlayhead();
});
video.addEventListener('error', () => { if (previewKey) toast('浏览器无法播放预览文件，请重新导入视频。'); });
$('timeline').addEventListener('click', event => {
  if (!duration()) return;
  playback = null;
  const rect = $('timeline').getBoundingClientRect();
  seek((event.clientX - rect.left) / rect.width * duration());
});
$('timeline').addEventListener('keydown', event => {
  if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  playback = null;
  seek(video.currentTime + (event.key === 'ArrowRight' ? 1 : -1) * (event.shiftKey ? 5 : .25));
});
$('previous').addEventListener('click', () => select(selected - 1, true));
$('next').addEventListener('click', () => select(selected + 1, true));
$('play-clip').addEventListener('click', () => play(selected, 'single'));
$('play-all').addEventListener('click', () => play(0, 'all'));
$('sensitivity').addEventListener('input', () => { $('sensitivity-value').textContent = $('sensitivity').value + '%'; });
$('import').addEventListener('click', () => {
  const path = $('source').value.trim();
  if (!path) { toast('请输入本地视频路径'); return; }
  if (subtitleDirty() && !confirm('当前字幕有未保存的修改，继续导入吗？')) return;
  playback = null; video.pause();
  perform('/api/source', {path}, -1);
});
$('source').addEventListener('keydown', event => { if (event.key === 'Enter') $('import').click(); });
function detectionParams() {
  return {sensitivity: Number($('sensitivity').value) / 100, pre: Number($('pre').value), post: Number($('post').value)};
}
$('close-compare').addEventListener('click', () => {
  comparing = false;
  render();
});
$('compare').addEventListener('click', () => {
  comparing = true;
  perform('/api/compare', detectionParams());
});
$('redetect').addEventListener('click', () => {
  if (state.clips.length && !confirm('重新识别会覆盖当前片段和手动边界，继续吗？')) return;
  playback = null; video.pause();
  comparing = false;
  perform('/api/detect', detectionParams(), 0);
});
function saveClips(clips, index) {
  playback = null;
  return perform('/api/edits', {clips}, index);
}
function editBoundaries() {
  if (!activeClip()) return;
  const start = Number($('start').value), end = Number($('end').value);
  if (!$('start').value || !$('end').value || start < 0 || end > duration() + .001 || end - start < .1) {
    toast('请填写有效的开始和结束时间，片段至少 0.1 秒'); return;
  }
  if (selected > 0 && start < state.clips[selected - 1].end) {
    toast('开始时间与上一片段重叠，请重新调整'); return;
  }
  playback = null;
  perform('/api/boundary', {index: selected, start, end}, selected);
}
$('review').addEventListener('click', () => {
  playback = null;
  video.pause();
  perform('/api/review', {index: selected}, selected);
});
$('close-review').addEventListener('click', () => {
  delete state.review;
  drawReview();
});
$('apply-review').addEventListener('click', () => {
  const result = state.review;
  if (!result || result.index !== selected) return;
  const clips = [...state.clips];
  clips.splice(selected, 1, ...result.clips);
  saveClips(clips, selected);
});
$('apply').addEventListener('click', editBoundaries);
$('start').addEventListener('keydown', event => { if (event.key === 'Enter') editBoundaries(); });
$('end').addEventListener('keydown', event => { if (event.key === 'Enter') editBoundaries(); });
$('set-start').addEventListener('click', () => { $('start').value = video.currentTime.toFixed(3); editBoundaries(); });
$('set-end').addEventListener('click', () => { $('end').value = video.currentTime.toFixed(3); editBoundaries(); });
$('delete').addEventListener('click', () => {
  const clips = state.clips.filter((_, index) => index !== selected);
  saveClips(clips, Math.min(selected, clips.length - 1));
});
$('add').addEventListener('click', () => {
  const start = Math.min(video.currentTime, duration());
  const overlap = state.clips.findIndex(clip => clip.start <= start && start < clip.end);
  if (overlap >= 0) { select(overlap, false); toast('播放头已处于保留片段'); return; }
  const index = state.clips.findIndex(clip => clip.start > start);
  const upper = index < 0 ? duration() : state.clips[index].start;
  const end = Math.min(start + 5, upper);
  if (end - start < .1) { toast('剩余空间不足 0.1 秒'); return; }
  const clips = [...state.clips];
  const position = index < 0 ? clips.length : index;
  clips.splice(position, 0, {start, end});
  saveClips(clips, position);
});
$('export').addEventListener('click', () => {
  if (subtitleDirty()) { toast('请先保存字幕修改'); return; }
  playback = null; video.pause();
  perform('/api/export', {clips: state.clips, subtitle_mode: $('subtitle-mode').value});
});
$('generate-subtitles').addEventListener('click', () => {
  if ((state.subtitles != null || subtitleDirty()) && !confirm('重新识别将替换目前的字幕，继续吗？')) return;
  playback = null; video.pause();
  perform('/api/subtitles/generate', {language: $('subtitle-language').value, profile: $('subtitle-profile').value});
});
$('show-subtitles').addEventListener('change', () => {
  subtitleTrack.mode = $('show-subtitles').checked ? 'showing' : 'hidden';
});
$('add-subtitle').addEventListener('click', () => {
  const start = Math.round(video.currentTime * 1000) / 1000;
  const next = draftSubtitles.filter(cue => cue.start > start).sort((a, b) => a.start - b.start)[0];
  const end = Math.min(start + 2, next?.start ?? duration(), duration());
  if (end - start < .08 || draftSubtitles.some(cue => cue.start <= start && start < cue.end)) {
    toast('请将播放头移至没有字幕的时间段'); return;
  }
  draftSubtitles.push({start, end, text: ''});
  draftSubtitles.sort((a, b) => a.start - b.start);
  drawSubtitleRows(); updateSubtitleControls();
  const index = draftSubtitles.findIndex(cue => cue.start === start);
  $('subtitle-list').children[index]?.querySelector('textarea')?.focus();
});
$('save-subtitles').addEventListener('click', () => {
  if (draftSubtitles.some(cue => !Number.isFinite(cue.start) || !Number.isFinite(cue.end) || !cue.text.trim())) {
    toast('请填写每条字幕的有效时间和文字'); return;
  }
  perform('/api/subtitles/save', {cues: draftSubtitles});
});
$('download-srt').addEventListener('click', event => {
  if (subtitleDirty() || !state.clips.length) { event.preventDefault(); toast('请先保存字幕修改并保留片段'); }
});
async function poll() {
  if (!polling || requesting) return;
  try {
    const next = await request('/api/state');
    applyState(next);
    polling = next.job.status === 'running';
  } catch (error) { $('status-message').textContent = '连接本地服务失败，正在重试…'; }
}
poll();
setInterval(poll, 800);
