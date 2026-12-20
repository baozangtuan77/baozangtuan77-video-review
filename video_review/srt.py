"""Pure-stdlib SRT subtitle parser and storyboard Markdown converter."""
from __future__ import annotations

import html
from pathlib import Path
import re
from typing import Any

_TIMECODE_RE = re.compile(
    r'^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})'
)
_ASS_TAG_RE = re.compile(r'\{\\[^}]*\}')
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_SENTENCE_END_RE = re.compile(r'[。！？!?]$')


def _to_seconds(hours: str | None, minutes: str, seconds: str, frac: str) -> float:
    h = int(hours) if hours else 0
    m = int(minutes)
    s = int(seconds)
    ms = int(frac.ljust(3, '0')[:3])
    return round(h * 3600 + m * 60 + s + ms / 1000.0, 3)


def _clean_subtitle_text(lines: list[str]) -> str:
    cleaned_parts: list[str] = []
    for raw in lines:
        part = _ASS_TAG_RE.sub('', raw)
        part = _HTML_TAG_RE.sub('', part)
        part = html.unescape(part)
        part = re.sub(r'\s+', ' ', part).strip()
        if part:
            cleaned_parts.append(part)
    if not cleaned_parts:
        return ''
    text = ' '.join(cleaned_parts)
    return re.sub(r'\s+', ' ', text).strip()


def parse_srt(text: str) -> list[dict[str, Any]]:
    """Parse SRT subtitle text into normalized cue dicts `{start, end, text}`."""
    if not text:
        return []
    normalized = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    blocks = re.split(r'\n[ \t]*\n+', normalized.strip())

    cues: list[dict[str, Any]] = []
    for block in blocks:
        raw_lines = [ln.strip() for ln in block.split('\n') if ln.strip() != '']
        if not raw_lines:
            continue
        tc_idx = -1
        tc_match = None
        for idx, ln in enumerate(raw_lines[:3]):
            m = _TIMECODE_RE.match(ln)
            if m:
                tc_idx = idx
                tc_match = m
                break
        if tc_match is None or tc_idx < 0:
            continue

        start = _to_seconds(tc_match.group(1), tc_match.group(2), tc_match.group(3), tc_match.group(4))
        end = _to_seconds(tc_match.group(5), tc_match.group(6), tc_match.group(7), tc_match.group(8))
        if end < start:
            end = start
        body_text = _clean_subtitle_text(raw_lines[tc_idx + 1:])
        if not body_text:
            continue
        cues.append({'start': start, 'end': end, 'text': body_text, 'cue_count': 1})

    cues.sort(key=lambda c: (c['start'], c['end']))
    return cues


def merge_srt_cues(
    cues: list[dict[str, Any]],
    *,
    merge_gap: float = 0.6,
    max_segment_sec: float = 12.0,
    max_chars: int = 80,
) -> list[dict[str, Any]]:
    """Merge adjacent subtitle cues separated by <= `merge_gap` seconds."""
    if not cues:
        return []
    gap_limit = max(0.0, float(merge_gap))
    merged: list[dict[str, Any]] = []
    for cue in cues:
        item = {
            'start': float(cue['start']),
            'end': float(cue['end']),
            'text': str(cue['text']).strip(),
            'cue_count': int(cue.get('cue_count') or 1),
        }
        if not merged or gap_limit <= 0.0:
            merged.append(item)
            continue

        prev = merged[-1]
        gap = item['start'] - prev['end']
        combined_dur = max(item['end'], prev['end']) - prev['start']
        combined_len = len(prev['text']) + len(item['text']) + 1
        ends_long_sentence = len(prev['text']) >= 36 and bool(_SENTENCE_END_RE.search(prev['text']))

        if (
            gap <= gap_limit + 1e-6
            and combined_dur <= max_segment_sec
            and combined_len <= max_chars
            and not ends_long_sentence
        ):
            prev['end'] = max(prev['end'], item['end'])
            prev['text'] = f"{prev['text']} {item['text']}".strip()
            prev['cue_count'] += item['cue_count']
        else:
            merged.append(item)
    return merged


def _fmt_mmss_tenths(sec: float) -> str:
    total_tenths = int(round(max(0.0, float(sec)) * 10))
    mins = total_tenths // 600
    rem = total_tenths % 600
    secs = rem // 10
    tenths = rem % 10
    return f'{mins:02d}:{secs:02d}.{tenths}'


def _md_cell(text: str) -> str:
    return re.sub(r'\s+', ' ', str(text or '')).replace('|', '｜').strip()


def srt_to_script_markdown(
    srt_source: str | Path,
    *,
    title: str = '',
    merge_gap: float = 0.6,
    source_name: str = '',
) -> str:
    """Convert an SRT file path or raw SRT text into review-ready storyboard Markdown."""
    if isinstance(srt_source, Path):
        raw_text = srt_source.read_text(encoding='utf-8-sig', errors='ignore')
        inferred_title = title.strip() or srt_source.stem
        src_label = source_name or srt_source.name
    else:
        raw_text = str(srt_source)
        inferred_title = title.strip() or '字幕口播对照表'
        src_label = source_name or 'subtitle.srt'

    cues = parse_srt(raw_text)
    segments = merge_srt_cues(cues, merge_gap=merge_gap)

    lines = [
        f'# {_md_cell(inferred_title)}',
        '',
        f'> 由字幕文件 `{_md_cell(src_label)}` 自动转换生成（共 {len(segments)} 段）；在审片台右栏「口播」Tab 点击任意时间码可直接跳帧。',
        '',
        '## 画面与转场',
        '',
        '| 镜号 | 时间 | 画面与字幕要点 | 口播原文 |',
        '|---|---|---|---|',
    ]

    for idx, seg in enumerate(segments, 1):
        shot_id = f'S{idx:02d}'
        time_range = f'{_fmt_mmss_tenths(seg["start"])}-{_fmt_mmss_tenths(seg["end"])}'
        note = f'字幕导入（{seg["cue_count"]} 句）' if seg['cue_count'] > 1 else '字幕导入'
        spoken = _md_cell(seg['text'])
        lines.append(f'| {shot_id} | {time_range} | {note} | {spoken} |')

    return '\n'.join(lines) + '\n'
