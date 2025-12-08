#!/usr/bin/env python3
"""
Daily time visualization + energy score reader for macOS Calendar.

The script:
- Pulls today's (and yesterday's) calendar events via JXA (osascript -l JavaScript).
- Applies tagging rules to find unlabelled tasks.
- Generates 10-minute time blocks, donut share stats, day-over-day deltas, and anomaly checks.
- Reads energy scores stored under the energy/ directory (rolling files supported).
- Outputs a ready-to-use HTML report with visual blocks + donut + comparison (optionally writes to a file).

No network access is required. Calendar access must be granted to the calling process.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


# --- Configuration defaults ---
TAG_PREFIXES = ["工作", "阅读", "健康", "家庭", "个人", "健身"]
COMPARE_DEFAULT_FALLBACK = ["睡眠", "工作", "健康", "阅读", "家庭日历", "无边泳池", "个人日常"]
ENERGY_MAX_BYTES = 200 * 1024  # 200 KB rolling threshold
BLOCK_MINUTES = 10
COLOR_PALETTE = [
    "#6dd36d",
    "#f8a541",
    "#f08ba0",
    "#9a9ea7",
    "#8d71ff",
    "#43b8e3",
    "#d2b06f",
    "#ffcc5c",
    "#6f9cff",
    "#b1e061",
]

LOCAL_TZ = datetime.now().astimezone().tzinfo


# --- Data structures ---
@dataclass
class CalendarEvent:
    title: str
    calendar: str
    start: datetime
    end: datetime
    notes: str

    def duration_minutes(self) -> int:
        return max(0, int((self.end - self.start).total_seconds() // 60))


@dataclass
class EnergyScores:
    date: str
    morning: Optional[dict]
    afternoon: Optional[dict]
    evening: Optional[dict]


@dataclass
class CategoryRule:
    name: str
    color: str
    calendars: List[str]
    keywords: List[str]
    tags: List[str]
    compare: bool = True


# --- Calendar ingestion ---
def fetch_events_for_day(target: date) -> List[CalendarEvent]:
    """Fetch events for the local day [00:00, 24:00) via JXA."""
    start_dt = datetime.combine(target, time.min).astimezone()
    end_dt = start_dt + timedelta(days=1)
    return fetch_events_between(start_dt, end_dt)


def fetch_events_between(start_dt: datetime, end_dt: datetime) -> List[CalendarEvent]:
    """Call JXA to read Calendar events within [start_dt, end_dt)."""
    jxa_script = r'''
    function run(argv) {
      const startISO = argv[0];
      const endISO = argv[1];
      const cal = Application('Calendar');
      const startDate = new Date(startISO);
      const endDate = new Date(endISO);

      function clean(text) {
        if (!text) return "";
        return text.replace(/\s+/g, " ").trim();
      }

      const rows = [];
      cal.calendars().forEach(c => {
        const events = c.events.whose({startDate: {"<": endDate}, endDate: {">": startDate}})();
        events.forEach(ev => {
          const s = new Date(ev.startDate());
          const e = new Date(ev.endDate());
          rows.push([
            clean(c.name()),
            s.toISOString(),
            e.toISOString(),
            clean(ev.summary()),
            clean(ev.description())
          ].join("||"));
        });
      });
      return rows.join("\n");
    }
    '''

    try:
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", jxa_script, start_dt.isoformat(), end_dt.isoformat()],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("osascript not available; cannot read Calendar data") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"osascript failed: {exc.stderr.strip()}") from exc

    events: List[CalendarEvent] = []
    for line in proc.stdout.strip().splitlines():
        if not line.strip():
            continue
        parts = line.split("||")
        if len(parts) != 5:
            continue
        cal_name, start_iso, end_iso, title, notes = parts
        start = parse_iso_to_local(start_iso)
        end = parse_iso_to_local(end_iso)
        events.append(CalendarEvent(title=title, calendar=cal_name, start=start, end=end, notes=notes))
    # Sort for deterministic output
    return sorted(events, key=lambda e: e.start)


def parse_iso_to_local(iso_str: str) -> datetime:
    """Parse ISO string (possibly with Z) and convert to local tz-aware datetime."""
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if dt.tzinfo:
        return dt.astimezone(LOCAL_TZ)
    return dt.replace(tzinfo=LOCAL_TZ)


def load_events_from_json(path: Path, target: date) -> List[CalendarEvent]:
    """
    Load events from a JSON file (list of dicts with at least start/end).
    Expected keys: start, end, title (optional), calendar (optional), notes (optional).
    Filters to events overlapping the target local day.
    """
    if not path.exists():
        raise FileNotFoundError(f"Events JSON not found: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError("Events JSON must be a list of objects.")

    start_dt = datetime.combine(target, time.min).astimezone()
    end_dt = start_dt + timedelta(days=1)
    events: List[CalendarEvent] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            s = parse_iso_to_local(str(item["start"]))
            e = parse_iso_to_local(str(item["end"]))
        except Exception:
            continue
        if e <= start_dt or s >= end_dt:
            continue
        cal_name = str(item.get("calendar", item.get("category", "导入日历")) or "导入日历")
        title = str(item.get("title", item.get("raw_title", "(无标题)")) or "(无标题)")
        notes = str(item.get("notes", "")) if item.get("notes") is not None else ""
        events.append(CalendarEvent(title=title, calendar=cal_name, start=s, end=e, notes=notes))
    return sorted(events, key=lambda e: e.start)


# --- Tagging and rules ---
TAG_PATTERN = re.compile(r"#\S+")


def has_note_tag(notes: str) -> bool:
    return bool(TAG_PATTERN.search(notes or ""))


def has_prefix_category(title: str) -> bool:
    clean_title = title.strip()
    for prefix in TAG_PREFIXES:
        if clean_title.startswith(f"{prefix}:") or clean_title.startswith(f"{prefix}："):
            return True
    return False


def is_categorized(event: CalendarEvent) -> bool:
    return has_note_tag(event.notes) or has_prefix_category(event.title)


def find_unlabeled(events: Iterable[CalendarEvent]) -> List[CalendarEvent]:
    return [evt for evt in events if not is_categorized(evt)]


# --- Energy file handling ---
def get_energy_for_date(target: date, energy_dir: Path) -> Optional[EnergyScores]:
    """Read the newest energy file for the given date."""
    energy_dir.mkdir(parents=True, exist_ok=True)
    base = target.isoformat()
    candidates = sorted(energy_dir.glob(f"{base}*.json"))
    if not candidates:
        return None
    # Pick the file with the largest suffix (latest roll)
    chosen = sorted(candidates, key=lambda p: p.stem)[-1]
    try:
        data = json.loads(chosen.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return EnergyScores(
        date=data.get("date", base),
        morning=data.get("morning"),
        afternoon=data.get("afternoon"),
        evening=data.get("evening"),
    )


def append_energy_score(
    target: date,
    segment: str,
    score: int,
    time_str: str,
    energy_dir: Path,
) -> Path:
    """
    Append an energy score entry to the rolling JSON file.
    Creates/rolls files if they exceed ENERGY_MAX_BYTES.
    """
    energy_dir.mkdir(parents=True, exist_ok=True)
    base_name = target.isoformat()
    files = sorted(energy_dir.glob(f"{base_name}*.json"), key=lambda p: p.stem)
    target_file = files[-1] if files else energy_dir / f"{base_name}.json"

    if target_file.exists() and target_file.stat().st_size > ENERGY_MAX_BYTES:
        suffix = 1
        if "_" in target_file.stem:
            try:
                suffix = int(target_file.stem.split("_")[-1]) + 1
            except ValueError:
                suffix = 1
        target_file = energy_dir / f"{base_name}_{suffix}.json"

    payload = {}
    if target_file.exists():
        try:
            payload = json.loads(target_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}

    payload.setdefault("date", base_name)
    payload[segment] = {"score": score, "time": time_str}
    target_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target_file


# --- Time slicing and stats ---
def load_category_rules(path: Path) -> Tuple[List[CategoryRule], List[str]]:
    """
    Load categories from JSON.
    Expected shape:
    {
      "categories": [
        {"name": "健康", "color": "#6dd36d", "calendars": ["健康"], "keywords": ["跑步"], "tags": ["#健康"], "compare": true}
      ],
      "compare_keys": ["睡眠", "工作"]
    }
    """
    if not path.exists():
        return [], COMPARE_DEFAULT_FALLBACK

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return [], COMPARE_DEFAULT_FALLBACK

    categories: List[CategoryRule] = []
    for item in data.get("categories", []):
        try:
            categories.append(
                CategoryRule(
                    name=str(item["name"]),
                    color=str(item.get("color") or COLOR_PALETTE[len(categories) % len(COLOR_PALETTE)]),
                    calendars=[c.lower() for c in item.get("calendars", [])],
                    keywords=[k.lower() for k in item.get("keywords", [])],
                    tags=[t.lower() for t in item.get("tags", [])],
                    compare=bool(item.get("compare", True)),
                )
            )
        except KeyError:
            continue

    compare_keys = data.get("compare_keys", COMPARE_DEFAULT_FALLBACK)
    if isinstance(compare_keys, list):
        compare_keys = [str(k) for k in compare_keys]
    else:
        compare_keys = COMPARE_DEFAULT_FALLBACK
    return categories, compare_keys


def assign_dynamic_colors(keys: List[str]) -> Dict[str, str]:
    color_map: Dict[str, str] = {}
    for idx, key in enumerate(keys):
        color_map[key] = COLOR_PALETTE[idx % len(COLOR_PALETTE)]
    return color_map


def split_into_blocks(events: Iterable[CalendarEvent], minutes: int = BLOCK_MINUTES) -> List[Tuple[datetime, datetime, CalendarEvent]]:
    blocks: List[Tuple[datetime, datetime, CalendarEvent]] = []
    delta = timedelta(minutes=minutes)
    for evt in events:
        cursor = evt.start
        while cursor < evt.end:
            block_end = min(cursor + delta, evt.end)
            blocks.append((cursor, block_end, evt))
            cursor = block_end
    return sorted(blocks, key=lambda b: b[0])


def calendar_totals(events: Iterable[CalendarEvent]) -> Dict[str, int]:
    totals: Dict[str, int] = {}
    for evt in events:
        totals[evt.calendar] = totals.get(evt.calendar, 0) + evt.duration_minutes()
    return totals


def format_minutes(mins: int) -> str:
    hours, rem = divmod(mins, 60)
    if hours and rem:
        return f"{hours}h{rem}m"
    if hours:
        return f"{hours}h"
    return f"{rem}m"


def format_signed_minutes(delta: int) -> str:
    sign = "+" if delta >= 0 else "-"
    mins = abs(delta)
    hours, rem = divmod(mins, 60)
    if hours:
        return f"{sign}{hours}h{rem:02d}m"
    return f"{sign}{rem} min"


# --- Comparison and anomalies ---
def compare_days(
    today: Iterable[CalendarEvent],
    yesterday: Iterable[CalendarEvent],
    compare_keys: Sequence[str],
) -> List[str]:
    today_totals = calendar_totals(today)
    y_totals = calendar_totals(yesterday)
    lines: List[str] = []
    for key in compare_keys:
        delta = today_totals.get(key, 0) - y_totals.get(key, 0)
        if delta == 0:
            lines.append(f"- {key}：0 min")
        else:
            lines.append(f"- {key}：{format_signed_minutes(delta)}")
    return lines


def detect_anomalies(events: Iterable[CalendarEvent]) -> List[str]:
    events = list(events)
    anomalies: List[str] = []

    # Sleep fragmentation: more than one short sleep block
    sleep_events = [e for e in events if ("睡眠" in e.calendar) or ("睡眠" in e.title)]
    short_sleeps = [e for e in sleep_events if e.duration_minutes() <= 120]
    if len(short_sleeps) >= 2:
        anomalies.append("睡眠碎片化（多段短睡眠）")

    # Infinity pool
    pool_minutes = sum(e.duration_minutes() for e in events if "无边泳池" in e.calendar or "无边泳池" in e.title or "无边泳池" in e.notes)
    if pool_minutes > 90:
        anomalies.append("无边泳池 > 1.5h")

    # Long continuous work (> 90 min). Chain adjacent work blocks.
    work_events = [e for e in events if "工作" in e.calendar or has_prefix_category(e.title)]
    work_events.sort(key=lambda e: e.start)
    longest_chain = 0
    chain_start = None
    chain_end = None
    for evt in work_events:
        if chain_start is None:
            chain_start, chain_end = evt.start, evt.end
            continue
        gap = (evt.start - chain_end).total_seconds() / 60
        if gap <= BLOCK_MINUTES:  # treat close blocks as continuous
            chain_end = max(chain_end, evt.end)
        else:
            longest_chain = max(longest_chain, int((chain_end - chain_start).total_seconds() // 60))
            chain_start, chain_end = evt.start, evt.end
    if chain_start and chain_end:
        longest_chain = max(longest_chain, int((chain_end - chain_start).total_seconds() // 60))
    if longest_chain > 90:
        anomalies.append("连续工作超过 90 min")

    return anomalies


def classify_event(evt: CalendarEvent, rules: List[CategoryRule], dynamic_colors: Dict[str, str]) -> Tuple[str, str]:
    title_lower = (evt.title or "").lower()
    notes_lower = (evt.notes or "").lower()
    cal_lower = (evt.calendar or "").lower()

    for rule in rules:
        if cal_lower in rule.calendars:
            dynamic_colors.setdefault(rule.name, rule.color)
            return rule.name, dynamic_colors[rule.name]
        if any(kw in title_lower or kw in notes_lower for kw in rule.keywords):
            dynamic_colors.setdefault(rule.name, rule.color)
            return rule.name, dynamic_colors[rule.name]
        if any(tag in title_lower or tag in notes_lower for tag in rule.tags):
            dynamic_colors.setdefault(rule.name, rule.color)
            return rule.name, dynamic_colors[rule.name]

    # Fallback: use calendar name as category with auto color
    fallback = evt.calendar or "未分类"
    color = dynamic_colors.get(fallback)
    if color is None:
        color = COLOR_PALETTE[len(dynamic_colors) % len(COLOR_PALETTE)]
        dynamic_colors[fallback] = color
    return fallback, color


def collect_incidents(events: Iterable[CalendarEvent]) -> List[dict]:
    """Collect tasks marked with #突发."""
    incidents = []
    for evt in events:
        text_blob = f"{evt.title} {evt.notes}"
        if "#突发" in text_blob:
            incidents.append(
                {
                    "time": f"{evt.start.strftime('%H:%M')}-{evt.end.strftime('%H:%M')}",
                    "title": evt.title or "(无标题)",
                    "tag": "#突发",
                }
            )
    return incidents


# --- Markdown builders ---
def build_time_block_section(blocks: Iterable[Tuple[datetime, datetime, CalendarEvent]]) -> str:
    lines = []
    for start, end, evt in blocks:
        lines.append(f"- {start.strftime('%H:%M')} - {end.strftime('%H:%M')} {evt.calendar}｜{evt.title or '(无标题)'}")
    return "\n".join(lines) if lines else "（无日程）"


def build_ring_section(events: Iterable[CalendarEvent]) -> str:
    totals = calendar_totals(events)
    total_minutes = sum(totals.values()) or 1
    lines = []
    for cal, mins in sorted(totals.items(), key=lambda kv: kv[1], reverse=True):
        percent = mins / total_minutes * 100
        lines.append(f"- {cal}: {percent:.1f}% ({format_minutes(mins)})")
    return "\n".join(lines) if lines else "（无数据）"


def build_energy_section(scores: Optional[EnergyScores]) -> str:
    if not scores:
        return "（未找到精力记录）"

    def fmt(segment: Optional[dict]) -> str:
        if not segment:
            return "未记录"
        score = segment.get("score", "-")
        t = segment.get("time", "--:--")
        return f"{score}（{t}）"

    return "\n".join(
        [
            f"- 上午：{fmt(scores.morning)}",
            f"- 下午：{fmt(scores.afternoon)}",
            f"- 晚上：{fmt(scores.evening)}",
        ]
    )


def build_incident_section(incidents: List[dict]) -> str:
    if not incidents:
        return "（无突发任务）"
    return "\n".join([f"- {item['time']} {item['title']} ({item['tag']})" for item in incidents])


def build_unlabeled_section(unlabeled: List[CalendarEvent]) -> str:
    if not unlabeled:
        return "（全部已分类）"
    return "\n".join(
        [f"- {evt.start.strftime('%H:%M')} - {evt.end.strftime('%H:%M')} {evt.title or '(无标题)'}" for evt in unlabeled]
    )


def build_anomaly_section(anomalies: List[str]) -> str:
    return "\n".join([f"- {a}" for a in anomalies]) if anomalies else "（暂无异常）"


def build_time_blocks_html(blocks: List[Tuple[datetime, datetime, str, str]], block_minutes: int) -> str:
    rows = []
    for hour in range(24):
        hour_blocks = [b for b in blocks if b[0].hour == hour]
        cells = []
        for start, end, cat, color in sorted(hour_blocks, key=lambda b: b[0]):
            tooltip = f"{start.strftime('%H:%M')} - {end.strftime('%H:%M')} {cat}"
            cells.append(f'<div class="cell" title="{tooltip}" style="background:{color}"></div>')
        missing = max(0, int(60 / block_minutes) - len(cells))
        cells.extend('<div class="cell empty"></div>' for _ in range(missing))
        label = f"{hour:02d}:00"
        rows.append(f'<div class="row"><div class="label">{label}</div><div class="cells">{"".join(cells)}</div></div>')
    return "\n".join(rows)


def donut_paths(totals: Dict[str, int], colors: Dict[str, str]) -> str:
    total = sum(totals.values()) or 1
    radius_outer = 120
    radius_inner = 72
    center = 140
    angle = -90.0

    def polar(r: float, a_deg: float) -> Tuple[float, float]:
        from math import cos, sin, radians

        a = radians(a_deg)
        return center + r * cos(a), center + r * sin(a)

    parts = []
    for name, mins in sorted(totals.items(), key=lambda kv: kv[1], reverse=True):
        if mins <= 0:
            continue
        sweep = mins / total * 360.0
        start_angle = angle
        end_angle = angle + sweep
        sx, sy = polar(radius_outer, start_angle)
        ex, ey = polar(radius_outer, end_angle)
        lsx, lsy = polar(radius_inner, end_angle)
        lpx, lpy = polar(radius_inner, start_angle)
        large = 1 if sweep > 180 else 0
        d = (
            f"M {sx:.2f},{sy:.2f} "
            f"A {radius_outer},{radius_outer} 0 {large} 1 {ex:.2f},{ey:.2f} "
            f"L {lsx:.2f},{lsy:.2f} "
            f"A {radius_inner},{radius_inner} 0 {large} 0 {lpx:.2f},{lpy:.2f} Z"
        )
        parts.append(f'<path d="{d}" fill="{colors.get(name, "#888")}" stroke="none"><title>{name}: {mins} min</title></path>')
        angle = end_angle
    return "\n".join(parts)


def build_legend_html(totals: Dict[str, int], colors: Dict[str, str]) -> str:
    total = sum(totals.values()) or 1
    items = []
    for name, mins in sorted(totals.items(), key=lambda kv: kv[1], reverse=True):
        percent = mins / total * 100
        items.append(
            f'<div class="legend-item"><span class="dot" style="background:{colors.get(name, "#888")}"></span>'
            f'<span class="legend-name">{name}</span>'
            f'<span class="legend-value">{percent:.1f}% · {format_minutes(mins)}</span></div>'
        )
    return "\n".join(items) if items else "<div class=\"muted\">（无数据）</div>"


def build_comparison_html(today_totals: Dict[str, int], yesterday_totals: Dict[str, int], keys: Sequence[str], colors: Dict[str, str]) -> str:
    items = []
    for key in keys:
        t = today_totals.get(key, 0)
        y = yesterday_totals.get(key, 0)
        delta = t - y
        percent = ((t - y) / y * 100) if y else (None if t == 0 else 100.0)
        trend = "0 min"
        trend_class = ""
        if delta:
            sign = "+" if delta > 0 else "-"
            trend = f"{sign}{format_minutes(abs(delta))}"
            trend_class = "up" if delta > 0 else "down"
        percent_str = "N/A" if percent is None else f"{percent:+.0f}%"
        items.append(
            f'<div class="compare-row">'
            f'<span class="dot" style="background:{colors.get(key, "#888")}"></span>'
            f'<span class="name">{key}</span>'
            f'<span class="val">{format_minutes(t)}</span>'
            f'<span class="delta {trend_class}">{trend}</span>'
            f'<span class="pct {trend_class}">{percent_str}</span>'
            f'</div>'
        )
    return "\n".join(items) if items else "<div class=\"muted\">（无对比数据）</div>"


def build_html_report(
    target: date,
    block_minutes: int,
    blocks: List[Tuple[datetime, datetime, str, str]],
    totals: Dict[str, int],
    yesterday_totals: Dict[str, int],
    compare_keys: Sequence[str],
    colors: Dict[str, str],
    energy_md: str,
    anomalies: List[str],
    incidents: List[dict],
) -> str:
    block_cols = max(1, int(60 / block_minutes))
    time_block_html = build_time_blocks_html(blocks, block_minutes)
    donut_svg = donut_paths(totals, colors)
    legend_html = build_legend_html(totals, colors)
    comparison_html = build_comparison_html(totals, yesterday_totals, compare_keys, colors)
    anomaly_html = build_anomaly_section(anomalies)
    incident_html = build_incident_section(incidents)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>每日时间报告 {target.isoformat()}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
      background: #0e1014;
      color: #e9edf4;
      margin: 0;
      padding: 24px;
    }}
    .card {{
      background: #161922;
      border-radius: 16px;
      padding: 20px;
      margin-bottom: 20px;
      box-shadow: 0 12px 28px rgba(0,0,0,0.35);
    }}
    h1 {{ margin: 0 0 8px 0; }}
    h2 {{
      margin: 0 0 12px 0;
      font-size: 18px;
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .muted {{ color: #8c92a3; }}
    .grid {{ display: flex; gap: 12px; flex-wrap: wrap; }}
    .block-grid {{ width: 100%; }}
    .row {{ display: grid; grid-template-columns: 60px repeat({block_cols}, 1fr); align-items: center; gap: 4px; margin-bottom: 6px; }}
    .label {{ color: #8c92a3; font-size: 12px; text-align: right; padding-right: 6px; }}
    .cells {{ display: grid; grid-template-columns: repeat({block_cols}, 1fr); gap: 4px; }}
    .cell {{
      width: 12px; height: 12px;
      border-radius: 4px;
      background: #2a2f3d;
      box-shadow: inset 0 0 0 1px rgba(255,255,255,0.02);
    }}
    .cell.empty {{ background: #1f2431; }}
    .legend-item {{ display: flex; align-items: center; gap: 8px; margin: 6px 0; }}
    .dot {{
      width: 12px; height: 12px; border-radius: 50%;
      display: inline-block; flex-shrink: 0;
    }}
    .legend-name {{ flex: 1; }}
    .legend-value {{ color: #cfd6e6; font-variant-numeric: tabular-nums; }}
    .donut {{
      width: 280px; height: 280px;
    }}
    .compare-row {{
      display: grid;
      grid-template-columns: 16px 1fr 80px 80px 60px;
      align-items: center;
      gap: 8px;
      padding: 6px 0;
      border-bottom: 1px solid rgba(255,255,255,0.03);
      font-variant-numeric: tabular-nums;
    }}
    .compare-row:last-child {{ border-bottom: none; }}
    .compare-row .name {{ color: #e9edf4; }}
    .compare-row .val {{ color: #cfd6e6; text-align: right; }}
    .delta {{ text-align: right; }}
    .pct {{ text-align: right; color: #cfd6e6; }}
    .up {{ color: #7ad66c; }}
    .down {{ color: #f08ba0; }}
    .pill-list span {{ display: inline-block; background: #1f2431; padding: 6px 10px; border-radius: 12px; margin: 4px; }}
  </style>
</head>
<body>
  <h1>每日时间报告 · {target.isoformat()}</h1>

  <div class="card">
    <h2>一天的时间块 <span class="muted">(每块 {block_minutes} 分钟)</span></h2>
    <div class="block-grid">
      {time_block_html}
    </div>
  </div>

  <div class="card">
    <h2>一天的日历占比</h2>
    <div class="grid">
      <svg class="donut" viewBox="0 0 280 280">{donut_svg}</svg>
      <div style="flex:1; min-width:240px;">{legend_html}</div>
    </div>
  </div>

  <div class="card">
    <h2>昨日对比</h2>
    {comparison_html}
  </div>

  <div class="card">
    <h2>今日异常</h2>
    {anomaly_html}
  </div>

  <div class="card">
    <h2>精力评分</h2>
    <pre class="muted" style="white-space:pre-wrap;">{energy_md}</pre>
  </div>

  <div class="card">
    <h2>突发任务</h2>
    {incident_html}
  </div>
</body>
</html>
"""


def parse_date_arg(date_str: Optional[str]) -> date:
    if not date_str:
        return datetime.now().astimezone().date()
    return datetime.strptime(date_str, "%Y-%m-%d").date()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate daily time visualization (HTML) and energy summary from Calendar.")
    parser.add_argument("--date", type=str, help="Target date YYYY-MM-DD (default: today)")
    parser.add_argument("--output", type=Path, default=Path("html/output/daily_report.html"), help="Write HTML output to this file")
    parser.add_argument("--categories", type=Path, default=Path("categories.json"), help="Category rules JSON (optional)")
    parser.add_argument("--events-json", type=Path, help="Optional events JSON input (bypass Calendar/JXA)")
    parser.add_argument("--energy-dir", type=Path, default=Path("energy"), help="Directory for energy score files")
    parser.add_argument("--block-mins", type=int, default=BLOCK_MINUTES, help="Block size in minutes (default: 10)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    target_date = parse_date_arg(args.date)
    rules, config_compare_keys = load_category_rules(args.categories)
    dynamic_colors: Dict[str, str] = {}

    if args.events_json:
        events_today = load_events_from_json(args.events_json, target_date)
        events_yesterday = load_events_from_json(args.events_json, target_date - timedelta(days=1))
    else:
        events_today = fetch_events_for_day(target_date)
        events_yesterday = fetch_events_for_day(target_date - timedelta(days=1))

    # Classification + color
    dynamic_colors.clear()
    totals_today: Dict[str, int] = {}
    block_items: List[Tuple[datetime, datetime, str, str]] = []
    for evt in events_today:
        cat, color = classify_event(evt, rules, dynamic_colors)
        duration = evt.duration_minutes()
        totals_today[cat] = totals_today.get(cat, 0) + duration
        cursor = evt.start
        delta = timedelta(minutes=args.block_mins)
        while cursor < evt.end:
            block_end = min(cursor + delta, evt.end)
            block_items.append((cursor, block_end, cat, color))
            cursor = block_end

    # Yesterday totals (for comparison)
    totals_yesterday: Dict[str, int] = {}
    for evt in events_yesterday:
        cat, _ = classify_event(evt, rules, dynamic_colors)
        totals_yesterday[cat] = totals_yesterday.get(cat, 0) + evt.duration_minutes()

    # Choose comparison keys: configured or derived from today's categories
    compare_keys = config_compare_keys or list(totals_today.keys())

    anomalies = detect_anomalies(events_today)
    energy_scores = get_energy_for_date(target_date, args.energy_dir)
    incidents = collect_incidents(events_today)

    html = build_html_report(
        target=target_date,
        block_minutes=args.block_mins,
        blocks=block_items,
        totals=totals_today,
        yesterday_totals=totals_yesterday,
        compare_keys=compare_keys,
        colors=dynamic_colors,
        energy_md=build_energy_section(energy_scores),
        anomalies=anomalies,
        incidents=incidents,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(html, encoding="utf-8")
    print(f"Wrote report to {args.output}")


if __name__ == "__main__":
    main()
