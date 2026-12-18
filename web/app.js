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
const closeupVideo = $('closeup-video');
let closeupSourceKey = '';
let closeupFilesKey = '';
let closeupEditKey = '';
let closeupSelected = -1;
let closeupPreview = null;
let closeupAnimation = null;

function time(seconds, precision = false) {
  const value = Math.max(0, Number(seconds) || 0);
  const rounded = precision ? Math.round(value * 10) / 10 : Math.floor(value);
  const minutes = Math.floor(rounded / 60);
  const rest = rounded - minutes * 60;
  return String(minutes).padStart(2, '0') + ':' + (precision ? rest.toFixed(1).padStart(4, '0') : String(Math.floor(rest)).padStart(2, '0'));
}
function duration() { return state.source?.duration || 0; }
function activeClip() { return state.clips[selected]; }
function isBusy() { return requesting || state.job.status === 'running' || state.highlight?.job.status === 'running'; }
function hasRunningJob(value) { return value.job.status === 'running' || value.highlight?.job.status === 'running'; }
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
    if (route === '/api/highlight/save') closeupEditKey = '';
    selected = preferredSelection;
    applyState(result);
    if (result.notice) toast(result.notice);
    polling = hasRunningJob(result);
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
  updateCloseupControls();
}
function render() {
  const job = state.highlight?.job.status === 'running' ? state.highlight.job : state.job;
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
  drawCloseupPanel();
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
function closeups() { return state.highlight ?? {files: [], imports: [], events: [], job: {status: 'idle'}}; }
function selectedCloseup() { return closeups().events[closeupSelected]; }
function closeupDuration() { return closeups().source?.duration || 0; }
function updateCloseupControls() {
  const data = closeups(), busy = isBusy(), item = selectedCloseup();
  $('closeup-source').disabled = busy || (!data.files.length && !data.imports?.length);
  $('analyze-closeup').disabled = $('closeup-source').disabled;
  $('upload-closeup').disabled = busy;
  $('closeup-path').disabled = busy;
  $('analyze-closeup-path').disabled = busy;
  $('preview-closeup').disabled = busy || !item;
  $('add-closeup').disabled = busy || !data.source;
  ['closeup-start','closeup-end','closeup-zoom','closeup-x','closeup-y','pick-closeup','save-closeup','delete-closeup'].forEach(id => {
    $(id).disabled = busy || !item;
  });
  $('closeup-list').querySelectorAll('input').forEach(input => { input.disabled = busy; });
  $('render-closeups').disabled = busy || !data.events.some(event => event.enabled);
}
function drawCloseupPanel() {
  const data = closeups();
  const key = JSON.stringify([data.files,data.imports]);
  if (key !== closeupFilesKey) {
    const select = $('closeup-source');
    const previous = select.value;
    select.replaceChildren();
    for (const name of data.files) {
      const option = document.createElement('option'); option.value = option.textContent = name; select.append(option);
    }
    for (const path of data.imports ?? []) {
      const option = document.createElement('option'); option.value = 'import:' + path;
      option.textContent = `已导入 · ${path.split('/').pop()}`; option.title = path; select.append(option);
    }
    const values = [...select.options].map(option => option.value);
    const active = (data.imports ?? []).includes(data.source?.path) ? 'import:' + data.source.path : data.source?.name;
    select.value = values.includes(previous) ? previous : values.includes(active) ? active : values[0] || '';
    closeupFilesKey = key;
  }
  $('closeup-count').textContent = data.analyzed ? `${data.events.filter(event => event.enabled).length} / ${data.events.length} 处` : '未分析';
  $('closeup-status').textContent = data.job.message || '请选择已经导出的集锦，识别庆祝或舞动。';
  $('closeup-status').classList.toggle('error', data.job.status === 'error');
  $('closeup-progress').hidden = data.job.status !== 'running';
  $('closeup-progress').value = data.job.progress || 0;
  $('closeup-editor').hidden = !data.source || !data.preview;
  $('closeup-output').hidden = !data.output;
  $('closeup-output-path').textContent = data.output || '';
  $('closeup-output-srt').hidden = !data.output_subtitle;
  const source = data.preview ? data.source?.path : '';
  if (source !== closeupSourceKey) {
    stopCloseupPreview();
    closeupSourceKey = source;
    closeupSelected = -1;
    closeupEditKey = '';
    if (source) {
      closeupVideo.src = '/highlight/source?path=' + encodeURIComponent(source);
      $('closeup-stage').style.aspectRatio = `${data.source.width}/${data.source.height}`;
      if ((data.imports ?? []).includes(source)) {
        $('closeup-path').value = source;
        $('closeup-source').value = 'import:' + source;
      } else if (data.files.includes(data.source.name)) {
        $('closeup-source').value = data.source.name;
      }
    } else { closeupVideo.removeAttribute('src'); closeupVideo.load(); }
  }
  if (data.events.length) closeupSelected = Math.min(Math.max(closeupSelected, 0), data.events.length - 1);
  else closeupSelected = -1;
  drawCloseupList();
  drawCloseupEdit();
  updateCloseupTime();
}
function drawCloseupList() {
  const data = closeups(), list = $('closeup-list');
  list.replaceChildren();
  if (!data.events.length) {
    const empty = document.createElement('div'); empty.className = 'empty-list';
    empty.textContent = data.job.status === 'running' ? '正在分析集锦…' : '暂无特写候选，可以从播放头手动添加。';
    list.append(empty); return;
  }
  data.events.forEach((event,index) => {
    const row = document.createElement('div'); row.className = 'closeup-row' + (index === closeupSelected ? ' selected' : '');
    const check = document.createElement('input'); check.type = 'checkbox'; check.checked = event.enabled;
    check.setAttribute('aria-label', `启用特写 ${index + 1}`);
    check.addEventListener('change', () => {
      const events = data.events.map((entry,i) => i === index ? {...entry, enabled:check.checked} : entry);
      perform('/api/highlight/save', {events});
    });
    const button = document.createElement('button');
    const range = document.createElement('span'); range.textContent = `${time(event.start,true)}–${time(event.end,true)}`;
    const reason = document.createElement('span'); reason.className='reason'; reason.textContent = event.reason;
    button.append(range,reason); button.addEventListener('click', () => selectCloseup(index));
    row.append(check,button); list.append(row);
  });
}
function selectCloseup(index) {
  stopCloseupPreview();
  closeupSelected = index;
  closeupVideo.currentTime = selectedCloseup().start;
  closeupEditKey = '';
  drawCloseupList(); drawCloseupEdit(); updateCloseupControls(); updateCloseupTime();
}
function drawCloseupEdit() {
  const item = selectedCloseup();
  $('closeup-edit').hidden = !item;
  if (!item) { $('closeup-crop').hidden = true; return; }
  const key = JSON.stringify([closeupSourceKey,closeupSelected,item]);
  if (key !== closeupEditKey) {
    closeupEditKey = key;
    $('closeup-start').value = item.start;
    $('closeup-end').value = item.end;
    $('closeup-zoom').value = item.zoom;
    $('closeup-x').value = Math.round(item.x * 10000) / 100;
    $('closeup-y').value = Math.round(item.y * 10000) / 100;
    $('closeup-start').max = closeupDuration(); $('closeup-end').max = closeupDuration();
  }
  drawCloseupCrop();
}
function editedCloseup() {
  const event = selectedCloseup();
  if (!event) return null;
  const start = $('closeup-start').valueAsNumber, end = $('closeup-end').valueAsNumber;
  const zoom = $('closeup-zoom').valueAsNumber, x = $('closeup-x').valueAsNumber/100, y = $('closeup-y').valueAsNumber/100;
  if (![start,end,zoom,x,y].every(Number.isFinite) || start<0 || end>closeupDuration()+.001 || end-start<.4 || zoom<1.1 || zoom>3 || x<0 || x>1 || y<0 || y>1) return null;
  return {...event,start,end,zoom,x,y};
}
function closeupEdited() {
  const saved = selectedCloseup(), current = editedCloseup();
  return !!saved && (!current || ['start','end','zoom','x','y'].some(key => Math.abs(saved[key]-current[key]) > .00011));
}
function closeupCenter(event, second) {
  const path = event.path || [];
  if (!path.length) return [event.x,event.y];
  const mean = [1,2].map(i => path.reduce((sum,p) => sum+p[i],0)/path.length);
  const shift = [event.x-mean[0],event.y-mean[1]];
  const next = path.findIndex(p => p[0] >= second);
  let point;
  if (next <= 0) point = next === -1 ? path[path.length-1] : path[0];
  else {
    const a=path[next-1],b=path[next], f=(second-a[0])/(b[0]-a[0] || 1);
    point = [second,a[1]+(b[1]-a[1])*f,a[2]+(b[2]-a[2])*f];
  }
  return [1,2].map(i => Math.max(0,Math.min(1,point[i]+shift[i-1])));
}
function drawCloseupCrop() {
  const item = editedCloseup();
  $('closeup-crop').hidden = !item || !!closeupPreview;
  if (!item || closeupPreview) return;
  const [x,y] = closeupCenter(item,closeupVideo.currentTime);
  const side = 100/item.zoom;
  $('closeup-crop').style.cssText = `width:${side}%;height:${side}%;left:${Math.max(0,Math.min(100-side,x*100-side/2))}%;top:${Math.max(0,Math.min(100-side,y*100-side/2))}%`;
}
function updateCloseupTime() {
  $('closeup-time').textContent = `${time(closeupVideo.currentTime,true)} / ${time(closeupDuration(),true)}`;
  if (!closeupPreview) drawCloseupCrop();
}
function stopCloseupPreview() {
  if (closeupAnimation) cancelAnimationFrame(closeupAnimation);
  closeupAnimation = null;
  if (closeupPreview) closeupVideo.pause();
  closeupPreview = null;
  closeupVideo.controls = true;
  closeupVideo.style.transform = '';
  $('preview-closeup').textContent = '▶ 预览特写';
  $('closeup-pick').hidden = true;
  drawCloseupCrop();
}
function animateCloseup() {
  const event = closeupPreview;
  if (!event) return;
  const second = closeupVideo.currentTime;
  if (second >= event.end || closeupVideo.ended) { stopCloseupPreview(); return; }
  const ramp = Math.min(.38,(event.end-event.start)/3);
  const phase = Math.max(0,Math.min(1,(second-event.start)/ramp,(event.end-second)/ramp));
  const zoom = 1+(event.zoom-1)*(1-Math.cos(Math.PI*phase))/2;
  let [x,y] = closeupCenter(event,second);
  x = Math.max(.5/zoom,Math.min(1-.5/zoom,x)); y = Math.max(.5/zoom,Math.min(1-.5/zoom,y));
  closeupVideo.style.transform = `translate(${(.5-x)*100*zoom}%,${(.5-y)*100*zoom}%) scale(${zoom})`;
  closeupAnimation = requestAnimationFrame(animateCloseup);
}
closeupVideo.addEventListener('timeupdate',updateCloseupTime);
closeupVideo.addEventListener('loadedmetadata',() => {
  if (selectedCloseup()) closeupVideo.currentTime = selectedCloseup().start;
  updateCloseupTime();
});
$('preview-closeup').addEventListener('click',async () => {
  if (closeupPreview) { stopCloseupPreview(); return; }
  const event = editedCloseup();
  if (!event) { toast('请填写有效的特写时间和倍率'); return; }
  closeupPreview = event;
  closeupVideo.controls = false;
  $('closeup-crop').hidden = true;
  $('preview-closeup').textContent = '⏸ 结束预览';
  closeupVideo.currentTime = event.start;
  try { await closeupVideo.play(); animateCloseup(); } catch (error) { stopCloseupPreview(); toast(error.message); }
});
$('pick-closeup').addEventListener('click', () => {
  stopCloseupPreview(); closeupVideo.pause(); $('closeup-pick').hidden = false;
});
$('closeup-pick').addEventListener('click',event => {
  const rect = $('closeup-stage').getBoundingClientRect();
  $('closeup-x').value = ((event.clientX-rect.left)/rect.width*100).toFixed(2);
  $('closeup-y').value = ((event.clientY-rect.top)/rect.height*100).toFixed(2);
  $('closeup-pick').hidden = true; drawCloseupCrop();
});
['closeup-start','closeup-end','closeup-zoom','closeup-x','closeup-y'].forEach(id => $(id).addEventListener('input',drawCloseupCrop));
$('analyze-closeup').addEventListener('click',() => {
  const filename = $('closeup-source').value;
  const imported = filename.startsWith('import:');
  const path = imported ? filename.slice(7) : '';
  const force = (imported ? path === closeups().source?.path : filename === closeups().source?.name) && closeups().analyzed;
  if (force && !confirm('重新识别将替换当前特写建议，继续吗？')) return;
  stopCloseupPreview(); closeupVideo.pause();
  if (imported) perform('/api/highlight/analyze-path',{path,force});
  else perform('/api/highlight/analyze',{filename,force});
});
$('analyze-closeup-path').addEventListener('click',() => {
  const path = $('closeup-path').value.trim();
  if (!path) { toast('请输入剪辑好的本地视频路径'); return; }
  stopCloseupPreview(); closeupVideo.pause();
  perform('/api/highlight/analyze-path',{path});
});
$('closeup-path').addEventListener('keydown',event => { if (event.key==='Enter') $('analyze-closeup-path').click(); });
$('upload-closeup').addEventListener('click', () => $('closeup-file').click());
$('closeup-file').addEventListener('change', async () => {
  const file = $('closeup-file').files[0];
  $('closeup-file').value = '';
  if (!file || isBusy()) return;
  stopCloseupPreview(); closeupVideo.pause(); video.pause();
  requesting = true; updateControls();
  $('closeup-status').textContent = '正在将视频保存到本机…';
  $('closeup-progress').hidden = false; $('closeup-progress').value = 0;
  try {
    const result = await new Promise((resolve,reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST','/api/highlight/upload');
      xhr.setRequestHeader('Content-Type','application/octet-stream');
      xhr.setRequestHeader('X-Video-Name',encodeURIComponent(file.name));
      xhr.upload.onprogress = event => { if (event.lengthComputable) $('closeup-progress').value = event.loaded/event.total; };
      xhr.onload = () => {
        try { const data=JSON.parse(xhr.responseText); if (xhr.status>=200 && xhr.status<300) resolve(data); else reject(new Error(data.error || '导入失败')); }
        catch (error) { reject(error); }
      };
      xhr.onerror = () => reject(new Error('本地视频传输失败，请重试'));
      xhr.onabort = () => reject(new Error('视频传输已取消'));
      xhr.send(file);
    });
    applyState(result); polling = hasRunningJob(result);
  } catch(error) {
    toast(error.message);
    try { const next = await request('/api/state'); applyState(next); polling = hasRunningJob(next); } catch (_) { $('closeup-progress').hidden = true; }
  } finally { requesting = false; updateControls(); }
});
$('save-closeup').addEventListener('click',() => {
  const item = editedCloseup();
  if (!item) { toast('请填写有效的时间、倍率和中心'); return; }
  const events = closeups().events.map((event,index) => index===closeupSelected ? item : event);
  perform('/api/highlight/save',{events});
});
$('delete-closeup').addEventListener('click',() => {
  stopCloseupPreview();
  perform('/api/highlight/save',{events:closeups().events.filter((_,index)=>index!==closeupSelected)});
});
$('add-closeup').addEventListener('click',() => {
  stopCloseupPreview();
  const start = Math.max(0,Math.min(closeupVideo.currentTime,closeupDuration()-.4));
  const end = Math.min(start+2.5,closeupDuration());
  const event = {start,end,x:.5,y:.5,zoom:2.0,enabled:true,path:[],reason:'手动特写',score:0};
  const events = [...closeups().events,event].sort((a,b)=>a.start-b.start);
  closeupSelected = events.indexOf(event);
  perform('/api/highlight/save',{events});
});
$('render-closeups').addEventListener('click',() => {
  if (closeupEdited()) { toast('请先保存当前特写修改'); return; }
  stopCloseupPreview(); closeupVideo.pause();
  perform('/api/highlight/render',{});
});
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
    polling = hasRunningJob(next);
  } catch (error) { $('status-message').textContent = '连接本地服务失败，正在重试…'; }
}
poll();
setInterval(poll, 800);
