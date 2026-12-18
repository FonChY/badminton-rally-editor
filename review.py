"""Second-pass review of ambiguous rallies using cached per-player movement."""
from statistics import mean

from detector import percentile, runs, smooth

LONG_CLIP_SECONDS = 16.0


class Review:
    def __init__(self, features):
        self.fps = features['fps']
        self.audio = features['audio']
        near, far = smooth(features['near'], 2), smooth(features['far'], 2)
        near_scale, far_scale = max(.002, percentile(near, .83)), max(.001, percentile(far, .83))
        self.movement = [.64 * n / near_scale + .36 * f / far_scale for n, f in zip(near, far)]
        self.spread = smooth(features.get('spread', [0] * len(near)), 2)
        self.available = all(features.get(key) for key in ('fast_players', 'reactive_players', 'walking_players',
                                                            'moving_sides', 'still_players', 'tracked_players'))
        if not self.available:
            self.recovery = []
            return
        radius = max(2, round(self.fps * .75))
        self.fast = smooth(features['fast_players'], radius)
        self.reactive = smooth(features['reactive_players'], radius)
        self.walking = smooth(features['walking_players'], radius)
        self.sides = smooth(features['moving_sides'], radius)
        self.still = smooth(features['still_players'], radius)
        self.tracked = smooth(features['tracked_players'], radius)
        self.raw_fast = features['fast_players']
        self.raw_sides = features['moving_sides']
        self.raw_reactive = features['reactive_players']
        self.recovery = self.find_recovery()

    def find_recovery(self):
        """Identify extended slow/one-sided movement separated by play evidence."""
        fps = self.fps
        movement, spread, audio = self.movement, self.spread, self.audio
        level = smooth(movement, round(fps * .625))
        zones = smooth(spread, round(fps * .625))
        slow, playing = [], []
        for index, (m, z, sides, fast, react, walks, still, tracked) in enumerate(zip(
                level, zones, self.sides, self.fast, self.reactive, self.walking, self.still, self.tracked)):
            nearby = slice(max(0, index - round(fps * .75)), index + round(fps * .75) + 1)
            contact = max(audio[nearby], default=0)
            peak, wide = max(movement[nearby], default=0), max(spread[nearby], default=0)
            active = ((sides >= 1.0 and m > .68 and z > .27 and
                       (fast > .22 or react > .45 or (peak > .95 and wide > .32))) or
                      (contact >= 2.3 and peak > .74 and wide > .28 and
                       (sides > .82 or (fast > .25 and react > .25))) or
                      (contact >= 3.6 and peak > .70) or
                      (m > 1.10 and z > .34 and (sides > .80 or tracked < 1.2)) or
                      (peak > .90 and wide > .36 and sides > .85))
            returning = (tracked >= 1.25 and sides < 1.05 and react < .65 and fast < .75 and
                         (walks + still >= .75 or (m < .68 and z < .28)))
            playing.append(active)
            slow.append(returning or (m < .48 and z < .25))
        periods = []
        for first, last in runs([not value for value in playing], 0):
            quiet = slow[first:last + 1]
            for start, end in runs(quiet, round(fps * .75)):
                length = end - start + 1
                if length / fps < 2.5 or sum(quiet[start:end + 1]) / length < .64:
                    continue
                periods.append([first + start, first + end])
        # Brief isolated gestures during a pickup must not turn a long pause
        # into two false rallies. A rapid multi-side burst or sharp stroke
        # blocks this combining step.
        combined = []
        for first, last in periods:
            if combined:
                previous = combined[-1]
                gap = first - previous[1] - 1
                if 0 < gap <= round(fps * 1.25):
                    interval = slice(previous[1] + 1, first)
                    rapid = (max(audio[interval], default=0) >= 3.2 or
                             (max(spread[interval], default=0) > .35 and max(movement[interval], default=0) > .92) or
                             (mean(self.sides[interval]) >= 1.15 and mean(self.fast[interval]) > .25))
                    if not rapid:
                        previous[1] = last
                        continue
            combined.append([first, last])
        return [(first / fps, (last + 1) / fps) for first, last in combined]

    def protect_boundaries(self, clips, duration, post):
        """Recover live activity just outside earlier cuts."""
        if not self.available:
            return clips
        fps = self.fps
        result = [clip.copy() for clip in clips]
        for index, clip in enumerate(result[:-1]):
            following = result[index + 1]
            gap = following['start'] - clip['end']
            if not 0 < gap <= 3.75:
                continue
            first, last = round(clip['end'] * fps), round(following['start'] * fps)
            if gap <= 1.0:
                # Serves can produce a sharp sound while the players are still
                # settled; keep the cut intact only without a subsequent burst.
                impact = max(self.audio[max(0, first - fps // 2):last + 1], default=0)
                following_motion = max(self.movement[last:min(len(self.movement), last + fps * 2)], default=0)
                if impact >= 3.2 and following_motion >= .75:
                    clip['end'] = following['start']
                    continue
            active = [i for i in range(first, min(last, len(self.movement)))
                      if self.movement[i] >= .75 and
                      (self.raw_fast[i] > 0 and self.spread[i] >= .28 or
                       self.raw_reactive[i] > 0 and self.spread[i] >= .24)]
            if len(active) >= 2 and active[0] - first <= round(fps * 1.5):
                clip['end'] = min(following['start'], duration, max(clip['end'], (active[-1] + 1) / fps + post))
        # Maintain a continuous clip if the retained ranges touch.
        merged = []
        for clip in result:
            if merged and clip['start'] <= merged[-1]['end']:
                merged[-1]['end'] = max(merged[-1]['end'], clip['end'])
            else:
                merged.append(clip)
        return [{key: round(value, 3) for key, value in clip.items()} for clip in merged]

    def short_exchange(self, clip, lower, upper, pre, post):
        """Recover a brief serve/return before a long bout of slow walking."""
        start, end = clip['start'], clip['end']
        if not any(first <= start + .5 and last >= end - .5 and last - first >= 5
                   for first, last in self.recovery):
            return None
        fps = self.fps
        left = max(0, round(max(lower, start - 2.75) * fps))
        right = min(len(self.movement), round(min(upper, start + 2.5) * fps))
        activity = self.movement[left:right]
        for begin, finish in runs([value >= .60 for value in activity], 0):
            begin += left
            finish += left
            if not .4 <= (finish - begin + 1) / fps <= 3.0:
                continue
            before = self.movement[max(left, begin - fps):begin]
            if len(before) < fps // 2 or min(before) > .35:
                continue
            contact = max(self.audio[max(left, begin - fps):finish + 1], default=0)
            sides = max(self.raw_sides[begin:finish + 1], default=0)
            if contact < 2.0 or sides < 2:
                continue
            new_start = max(lower, begin / fps - pre)
            new_end = min(upper, (finish + 1) / fps + min(post, .75))
            if new_end - new_start <= end - start - 1.5:
                return {'start': round(new_start, 3), 'end': round(new_end, 3)}
        return None

    def review_clip(self, clip, pre, post, lower, upper):
        result = self.inspect(clip, pre, post, lower=lower, upper=upper)
        if not self.available:
            return result
        fps = self.fps
        first, last = round(clip['start'] * fps), round(clip['end'] * fps)
        result['signals'] = {
            'fast_seconds': round(sum(value > 0 for value in self.raw_fast[first:last]) / fps, 1),
            'two_side_seconds': round(sum(value >= 2 for value in self.raw_sides[first:last]) / fps, 1),
            'recovery_seconds': round(sum(max(0, min(b, clip['end']) - max(a, clip['start'])) for a, b in self.recovery), 1),
        }
        # Recheck the immediate tail independently, without touching a neighbor.
        bound = min(len(self.movement), round(upper * fps), last + round(fps * 3.75))
        active = [i for i in range(last, bound) if self.movement[i] >= .75 and
                  (self.raw_fast[i] > 0 and self.spread[i] >= .28 or
                   self.raw_reactive[i] > 0 and self.spread[i] >= .24)]
        if (len(active) >= 2 and active[0] - last <= round(fps * 1.5) and
                result['clips'][-1]['end'] >= clip['end'] - .1):
            new_end = min(upper, (active[-1] + 1) / fps + post)
            if new_end >= clip['end'] + .125:
                result['clips'][-1]['end'] = round(new_end, 3)
                result['message'] = '末尾仍有快速运动或姿态变化，建议延长至完整结束'
        if result['clips'] == [clip] and result['signals']['recovery_seconds'] >= (clip['end'] - clip['start']) * .65:
            result['message'] = '此段以低速走位或静止为主，可能是短回合或换球过程，建议预览确认'
        return result

    def guard_review_gap(self, begin, end, clip, pre, post):
        """Check a proposed removal for a missed serve or continuing play."""
        fps = self.fps
        first, last = max(0, round(begin * fps)), min(len(self.movement), round(end * fps))
        if last <= first:
            return []
        protected = []
        # A high-motion tail right after the proposed cut may still contain
        # the last shot, even when players start walking immediately afterwards.
        early = self.movement[first:min(last, first + fps)]
        if early and mean(early) >= .88:
            for start, stop in runs([value < .65 for value in self.movement[first:last]], 0):
                if stop - start + 1 >= max(3, fps // 2):
                    begin = min(end, max(begin, (first + start) / fps + post))
                    break
            else:
                return []
        # Keep the start of the following exchange if its motion rises before
        # the tentative resume timestamp.
        if end < clip['end'] - .8 and end - begin >= .8:
            first, last = round(begin * fps), min(len(self.movement), round(end * fps))
            if last > first and mean(self.movement[max(first, last - fps):last]) >= .68:
                offset = max(first, last - fps * 4)
                for start, stop in runs([value >= .57 for value in self.movement[offset:last]], 1):
                    if offset + stop >= last - 2 and stop - start + 1 >= fps * .6:
                        end = max(begin, min(end, (offset + start) / fps - pre))
                        break
        # A sharp contact following settled players can be a short serve/return
        # that the broader walking detector missed. Give it an independent keep
        # window, even when the subsequent movement is relatively light.
        first, last = round(begin * fps), min(len(self.movement), round(end * fps))
        for index in range(first, last):
            if self.audio[index] < 2.9:
                continue
            before = self.movement[max(0, index - fps * 2):index]
            after = self.movement[index:min(len(self.movement), index + fps * 2)]
            if len(before) < fps or min(before) > .42 or max(after, default=0) < .53:
                continue
            if mean(before[-fps:]) > .58:
                continue
            protected.append((max(begin, index / fps - max(pre, 1.25)),
                              min(end, index / fps + max(post, 1.5))))
        remaining = []
        cursor = begin
        for left, right in sorted(protected):
            if left - cursor >= .8:
                remaining.append((cursor, left))
            cursor = max(cursor, right)
        if end - cursor >= .8:
            remaining.append((cursor, end))
        return remaining

    def inspect(self, clip, pre, post, automatic=False, lower=None, upper=None):
        """Propose source-time gaps within one candidate, preserving context."""
        start, end = clip['start'], clip['end']
        if not self.available:
            return {'clips': [clip.copy()], 'gaps': [], 'available': False, 'message': '当前素材缺少可用的人员追踪数据'}
        lower = start if lower is None else lower
        upper = end if upper is None else upper
        short = self.short_exchange(clip, lower, upper, pre, post)
        if short:
            gap = {'start': short['end'], 'end': end, 'reason': '短回合后长时间走位，已向前恢复发球'}
            return {'clips': [short], 'gaps': [gap], 'available': True, 'message': '发现可能遗漏的短回合起点'}
        gaps = []
        minimum = 4.0 if automatic else 2.5
        tail_buffer = post + .5  # extra protection of the last shot on second pass
        for first, last in self.recovery:
            if last <= start or first >= end:
                continue
            if last - first < minimum:
                continue
            remove_start, remove_end = max(start, first + tail_buffer), min(end, last - pre)
            if remove_end - remove_start < .8:
                continue
            # The automatic pass preserves an uncertain opening. A user can
            # inspect that interval separately in the review panel.
            if automatic and first < start + 1:
                continue
            if remove_start <= start + .8 or remove_end >= end - .8:
                if remove_start <= start + .8 and remove_end >= end - .8:
                    continue  # never discard an entire candidate on weak evidence
            for safe_start, safe_end in self.guard_review_gap(remove_start, remove_end, clip, pre, post):
                gaps.append({'start': round(safe_start, 3), 'end': round(safe_end, 3),
                             'reason': '持续低速走位或静止，缺少连续对抗信号'})
        kept = []
        cursor = start
        for gap in gaps:
            if gap['start'] - cursor >= .8:
                kept.append({'start': round(cursor, 3), 'end': gap['start']})
            cursor = max(cursor, gap['end'])
        if end - cursor >= .8:
            kept.append({'start': round(cursor, 3), 'end': round(end, 3)})
        message = '发现疑似回合间停顿，可按建议复核' if gaps else '未找到足够明确的可切除间歇，请保留或手动复核'
        return {'clips': kept or [clip.copy()], 'gaps': gaps, 'available': True, 'message': message}


def refine_candidates(features, clips, duration, pre, post):
    review = Review(features)
    protected = review.protect_boundaries(clips, duration, post)
    result = []
    for index, clip in enumerate(protected):
        lower = protected[index - 1]['end'] if index else 0
        upper = protected[index + 1]['start'] if index + 1 < len(protected) else duration
        if clip['end'] - clip['start'] >= LONG_CLIP_SECONDS:
            result.extend(review.inspect(clip, pre, post, automatic=True, lower=lower, upper=upper)['clips'])
        elif review.available:
            short = review.short_exchange(clip, lower, upper, pre, post)
            result.append(short or clip)
        else:
            result.append(clip)
    return result
