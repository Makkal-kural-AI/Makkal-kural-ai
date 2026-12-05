"""
Makkal Kural AI — UI Dashboard Modules
Exports: render_submit(), render_tracking(), render_public(), render_admin(),
         render_notifications_banner(), render_theme_toggle()

This module only defines functions. Importing it never renders anything and it
never calls st.set_page_config() — app.py owns the page configuration.

Voice input (no paid API, no API key):
1. Primary  — browser speech recognition via streamlit-mic-recorder
                (Web Speech API, Tamil ta-IN / English en-IN).
2. Backup   — local Whisper (openai-whisper package) running on this server
                with st.audio_input(). No OpenAI API is ever called.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

import streamlit as st
import database as _database
from classifier import classify_complaint, COMPLAINT_CATEGORIES as _CLASSIFIER_CATEGORIES
from custom_otp_component import otp_input
from database import (
    database_configured,
    fetch_complaints,
    get_complaint_by_tracking_id,
    get_setting,
    save_complaint,
    update_status,
)

try:
    import folium
    from streamlit_folium import st_folium
except ImportError:
    folium = None
    st_folium = None

try:
    from streamlit_mic_recorder import speech_to_text
except ImportError:
    speech_to_text = None

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

STATUSES = ["Submitted", "Pending", "In Progress", "Resolved"]
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 60
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_MAP_CENTER = (13.0827, 80.2707)  # Chennai
MAX_MAP_MARKERS = 1000
PUBLIC_TABLE_ROWS = 60

# Voice input languages: browser recognition code and Whisper language code.
VOICE_LANGUAGES = {
    "தமிழ் / Tanglish": {"browser": "ta-IN", "whisper": "ta"},
    "English": {"browser": "en-IN", "whisper": "en"},
}
# Local Whisper model. "tiny" is the smallest multilingual model. It can be
# changed with the optional WHISPER_MODEL setting (tiny, base or small).
WHISPER_MODELS = ("tiny", "base", "small")
MAX_AUDIO_BYTES = 15 * 1024 * 1024
_WHISPER_LOCK = threading.Lock()  # the shared model is used by one request at a time

# Single source of truth: the dropdown always matches classifier.py ("Other" is last).
COMPLAINT_CATEGORIES = list(_CLASSIFIER_CATEGORIES)
# Default choice on the Submit form: the category is detected from the complaint text by classifier.py.
AUTO_CATEGORY = "Auto-detect (recommended)"

# Citizens may write names or phone numbers in the free-text description, so it
# is hidden on the public page and its map. Admins always see it.
PUBLIC_SHOW_DESCRIPTION = False

_PENDING = {"pending", "new", "submitted", "open", "registered"}
_PROGRESS = {"in progress", "in-progress", "inprogress", "ongoing"}
_RESOLVED = {"resolved", "closed", "completed"}

BUCKET_COLORS = {
    "Pending": "red",
    "In Progress": "orange",
    "Resolved": "green",
    "Other": "gray",
}
CHART_COLORS = ["#2563eb", "#38bdf8", "#16a34a", "#f59e0b", "#8b5cf6", "#ef4444", "#ec4899", "#64748b"]
CHART_MAX_BARS = 8  # with 20+ categories, the smallest ones are grouped into one "+N more" bar

# Tamil Nadu (with a small margin, so Puducherry and border towns still work).
# Coordinates outside this box are treated as wrong and not shown on the map.
TN_BOUNDS = (7.8, 13.9, 75.9, 80.6)  # min lat, max lat, min lon, max lon

TN_DISTRICTS = [
    "Ariyalur", "Chengalpattu", "Chennai", "Coimbatore", "Cuddalore", "Dharmapuri",
    "Dindigul", "Erode", "Kallakurichi", "Kancheepuram", "Kanniyakumari", "Karur",
    "Krishnagiri", "Madurai", "Mayiladuthurai", "Nagapattinam", "Namakkal", "Nilgiris",
    "Perambalur", "Pudukkottai", "Ramanathapuram", "Ranipet", "Salem", "Sivaganga",
    "Tenkasi", "Thanjavur", "Theni", "Thoothukudi", "Tiruchirappalli", "Tirunelveli",
    "Tirupathur", "Tiruppur", "Tiruvallur", "Tiruvannamalai", "Tiruvarur", "Vellore",
    "Viluppuram", "Virudhunagar",
]
DISTRICT_PLACEHOLDER = "Select district"

# Fast instant coordinates for common localities (case-insensitive keys)
KNOWN_LOCATIONS: dict[str, tuple[float, float]] = {
    "chennai": (13.0827, 80.2707),
    "saidapet": (13.0231, 80.2206),
    "guindy": (13.0067, 80.2206),
    "kodambakkam": (13.0524, 80.2255),
    "t nagar": (13.0418, 80.2341),
    "t. nagar": (13.0418, 80.2341),
    "adyar": (13.0012, 80.2565),
    "mylapore": (13.0339, 80.2676),
    "velachery": (12.9815, 80.2180),
    "anna nagar": (13.0850, 80.2101),
    "tambaram": (12.9249, 80.1000),
    "chromepet": (12.9516, 80.1462),
    "porur": (13.0382, 80.1566),
    "madurai": (9.9252, 78.1198),
    "coimbatore": (11.0168, 76.9558),
    "trichy": (10.7905, 78.7047),
    "salem": (11.6643, 78.1460),
    "tirunelveli": (8.7139, 77.7567),
}


# --------------------------------------------------------------------------
# Data & Geocoding helpers
# --------------------------------------------------------------------------


def _text(value, default: str = "") -> str:
    """Convert a database value to clean text; None / NaN become `default`."""
    if value is None:
        return default
    if isinstance(value, float) and math.isnan(value):
        return default
    text = str(value).strip()
    return text or default


def _coord(value, low: float, high: float):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or not (low <= number <= high):
        return None
    return number


def _first_coord(row: dict, names: tuple, low: float, high: float):
    for name in names:
        number = _coord(row.get(name), low, high)
        if number is not None:
            return number
    return None


def _in_tamil_nadu(lat, lon) -> bool:
    if lat is None or lon is None:
        return False
    min_lat, max_lat, min_lon, max_lon = TN_BOUNDS
    return min_lat <= lat <= max_lat and min_lon <= lon <= max_lon


def _nominatim_lookup(query_text: str) -> tuple[float | None, float | None]:
    """Search India only, and accept only a result that lies inside Tamil Nadu."""
    try:
        query = quote(query_text)
        min_lat, max_lat, min_lon, max_lon = TN_BOUNDS
        url = (
            f"https://nominatim.openstreetmap.org/search?q={query}&format=json&limit=1"
            f"&countrycodes=in&viewbox={min_lon},{max_lat},{max_lon},{min_lat}&bounded=1"
        )
        req = Request(url, headers={"User-Agent": "MakkalKuralAI/1.0 (contact@makkalkural.ai)"})
        with urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data:
                lat = _coord(data[0].get("lat"), -90, 90)
                lon = _coord(data[0].get("lon"), -180, 180)
                if _in_tamil_nadu(lat, lon):
                    return lat, lon
    except Exception:
        pass
    return None, None


@st.cache_data(ttl=86400, show_spinner=False)
def resolve_coordinates(place_name: str) -> tuple[float | None, float | None]:
    """Resolve latitude and longitude from any village/area/town/city name."""
    cleaned = " ".join(_text(place_name).split())
    if not cleaned or cleaned.lower() in {"not provided", "unspecified", "none", "na", "n/a"}:
        return None, None

    key = cleaned.casefold()
    if key in KNOWN_LOCATIONS:
        return KNOWN_LOCATIONS[key]

    for known_key, coords in KNOWN_LOCATIONS.items():
        if known_key in key or key in known_key:
            return coords

    # Every search is limited to Tamil Nadu. There is no worldwide fallback any
    # more: that is what put pins in Spain and in the sea.
    lat, lon = _nominatim_lookup(f"{cleaned}, Tamil Nadu")
    if lat is not None and lon is not None:
        return lat, lon

    # "Murugan street, Ranipet" -> also try just the last part (the district).
    if "," in cleaned:
        last_part = cleaned.rsplit(",", 1)[1].strip()
        if last_part and last_part.casefold() != key:
            return resolve_coordinates(last_part)
    return None, None


def _parse_dt(value):
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(IST)


def status_bucket(status: str) -> str:
    key = _text(status).lower()
    if key in _PENDING:
        return "Pending"
    if key in _PROGRESS:
        return "In Progress"
    if key in _RESOLVED:
        return "Resolved"
    return "Other"


def normalise_record(row: dict) -> dict:
    """Normalises field names so tables, filters and maps never see None/NaN."""
    lat = _first_coord(row, ("latitude", "lat"), -90, 90)
    lon = _first_coord(row, ("longitude", "lng", "lon"), -180, 180)
    if not _in_tamil_nadu(lat, lon):
        # Missing, (0, 0), or a wrong pin saved earlier outside Tamil Nadu.
        lat, lon = None, None

    location = _text(row.get("location"), "Not provided")
    district = _text(row.get("district"))
    village = _text(row.get("village"))
    region = district or village or (location if location != "Not provided" else "")

    if lat is None or lon is None:
        lookup_place = village or location or district
        auto_lat, auto_lon = resolve_coordinates(lookup_place)
        if auto_lat is not None and auto_lon is not None:
            lat, lon = auto_lat, auto_lon

    status = _text(row.get("status"), "Pending")
    created = _parse_dt(row.get("created_at"))

    return {
        **row,
        "_tracking_id": _text(row.get("tracking_id"), _text(row.get("id"), "N/A")),
        "_category": _text(row.get("category"), "Uncategorized"),
        "_description": _text(row.get("description"), _text(row.get("complaint_text"))),
        "_description_original": _text(row.get("description_original")),
        "_status": status,
        "_bucket": status_bucket(status),
        "_location": location,
        "_region": " ".join(region.split()) or "Unspecified",
        "_latitude": lat,
        "_longitude": lon,
        "_created_at": created,
        "_resolution_notes": _text(row.get("resolution_note"), _text(row.get("resolution_notes"))),
    }


def _date_label(record: dict, with_time: bool = False) -> str:
    created = record.get("_created_at")
    if created is None:
        return "—"
    return created.strftime("%d %b %Y, %H:%M" if with_time else "%d %b %Y")


def _load_records() -> list[dict] | None:
    """Load and normalise complaints; shows an error and returns None on failure."""
    if not database_configured():
        st.warning(
            "The database is not configured. Set SUPABASE_URL and "
            "SUPABASE_SERVICE_ROLE_KEY on the server to load complaints."
        )
        return None
    rows, error = fetch_complaints()
    if error:
        st.error(error)
        return None
    return [normalise_record(item) for item in rows]


def _group_counts(values: list[str]) -> list[tuple[str, int]]:
    """Count values ignoring case, most common first."""
    labels: dict[str, str] = {}
    counts: Counter = Counter()
    for value in values:
        key = value.casefold()
        labels.setdefault(key, value)
        counts[key] += 1
    return [(labels[key], n) for key, n in counts.most_common()]


def _region_options(records: list[dict]) -> list[str]:
    return [label for label, _ in _group_counts([r["_region"] for r in records])][:60]


def _matches(record: dict, needle: str, include_description: bool) -> bool:
    if not needle:
        return True
    parts = [record["_tracking_id"], record["_category"], record["_location"]]
    if include_description:
        parts.append(record["_description"])
    return needle in " ".join(parts).casefold()


# --------------------------------------------------------------------------
# HTML / SVG building blocks (all dynamic text is escaped)
# --------------------------------------------------------------------------


def _esc(value) -> str:
    return html.escape(str(value)).replace("$", "&#36;")


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _pill(record: dict) -> str:
    bucket = record["_bucket"]
    status = str(record.get("_status", "")).strip().lower()
    if status == "submitted":
        css = "submitted"
    else:
        css = {"Pending": "pending", "In Progress": "progress", "Resolved": "resolved"}.get(bucket, "other")
    return f'<span class="mka-pill {css}">{_esc(record["_status"])}</span>'


def _axis(max_value: int) -> tuple[int, int]:
    """Return (step, top) for a y-axis with about four intervals."""
    raw = max(max_value, 1) / 4
    magnitude = 10 ** math.floor(math.log10(raw))
    step = magnitude
    for factor in (1, 2, 5, 10):
        step = factor * magnitude
        if raw <= step:
            break
    step = int(max(1, step))
    return step, step * math.ceil(max(max_value, 1) / step)


def _chart_frame(top: int, step: int, width: int, height: int, left: int, right: int, ptop: int, bottom: int) -> str:
    parts = []
    plot_h = height - ptop - bottom
    for tick in range(0, top + 1, step):
        y = ptop + plot_h - plot_h * tick / top
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" stroke="rgba(255,255,255,.10)" stroke-width="1"/>'
            f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="#94a3b8">{tick}</text>'
        )
    return "".join(parts)


def _bar_chart_svg(items: list[tuple[str, int]]) -> str:
    if not items:
        return '<div class="mka-empty-chart">No data yet</div>'
    width, left, right, ptop = 420, 38, 10, 16
    slot = (width - left - right) / len(items)
    # Tilt the labels when they are wider than their slot, so they never overlap.
    rotate = max(len(_shorten(label, 14)) for label, _ in items) * 6.2 > slot
    bottom = 64 if rotate else 40
    height = 254 if rotate else 230  # keeps the bars the same height
    step, top = _axis(max(v for _, v in items))
    plot_h = height - ptop - bottom
    bar_w = min(48, slot * 0.58)
    parts = [_chart_frame(top, step, width, height, left, right, ptop, bottom)]
    for i, (label, value) in enumerate(items):
        x = left + slot * i + (slot - bar_w) / 2
        h = plot_h * value / top
        y = ptop + plot_h - h
        color = CHART_COLORS[i % len(CHART_COLORS)]
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{h:.1f}" rx="3" fill="{color}"/>'
            f'<text x="{x + bar_w / 2:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="11" font-weight="700" fill="#f8fafc">{value}</text>'
        )
        cx = x + bar_w / 2
        if rotate:
            ly = height - bottom + 12
            parts.append(
                f'<text x="{cx:.1f}" y="{ly}" text-anchor="end" font-size="10.5" fill="#cbd5e1" '
                f'transform="rotate(-35 {cx:.1f} {ly})">{_esc(_shorten(label, 14))}</text>'
            )
        else:
            parts.append(
                f'<text x="{cx:.1f}" y="{height - bottom + 16}" text-anchor="middle" font-size="11" fill="#cbd5e1">{_esc(_shorten(label, 12))}</text>'
            )
    return f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Complaints by category" style="width:100%;height:auto">{"".join(parts)}</svg>'


def _line_chart_svg(points: list[tuple[str, int]]) -> str:
    if not points or not any(v for _, v in points):
        return '<div class="mka-empty-chart">No dated reports in this period</div>'
    width, height, left, right, ptop, bottom = 420, 230, 38, 26, 16, 40
    step, top = _axis(max(v for _, v in points))
    plot_h = height - ptop - bottom
    plot_w = width - left - right
    n = len(points)
    coords = []
    for i, (_, value) in enumerate(points):
        x = left + (plot_w * i / (n - 1) if n > 1 else plot_w / 2)
        y = ptop + plot_h - plot_h * value / top
        coords.append((x, y))
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    base = ptop + plot_h
    area = f"{coords[0][0]:.1f},{base} {line} {coords[-1][0]:.1f},{base}"
    parts = [
        _chart_frame(top, step, width, height, left, right, ptop, bottom),
        f'<polygon points="{area}" fill="rgba(96,165,250,.18)"/>',
        f'<polyline points="{line}" fill="none" stroke="#60a5fa" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>',
    ]
    for (label, value), (x, y) in zip(points, coords):
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="#0b1a30" stroke="#60a5fa" stroke-width="2"/>'
            f'<text x="{x:.1f}" y="{height - bottom + 16}" text-anchor="middle" font-size="11" fill="#cbd5e1">{_esc(label)}</text>'
        )
    return f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Reports received per day" style="width:100%;height:auto">{"".join(parts)}</svg>'


def _donut_svg(percent: int) -> str:
    radius = 34
    circumference = 2 * math.pi * radius
    arc = ""
    if percent > 0:
        arc = (
            f'<circle cx="42" cy="42" r="{radius}" fill="none" stroke="#4ade80" stroke-width="9" '
            f'stroke-linecap="round" stroke-dasharray="{circumference * percent / 100:.2f} {circumference:.2f}" '
            f'transform="rotate(-90 42 42)"/>'
        )
    return (
        '<svg viewBox="0 0 84 84" width="84" height="84" role="img" aria-label="Completion rate">'
        f'<circle cx="42" cy="42" r="{radius}" fill="none" stroke="rgba(255,255,255,.14)" stroke-width="9"/>{arc}'
        '<circle cx="42" cy="42" r="17" fill="#16a34a"/>'
        '<path d="M34 42l6 6 11-12" fill="none" stroke="#fff" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    )


def _kpi_html(total: int, pending: int, progress: int, resolved: int, rate: int) -> str:
    return (
        '<div class="mka-kpis">'
        f'<div class="mka-kpi"><span>Total Reports</span><b>{total}</b></div>'
        f'<div class="mka-kpi pending"><span>Pending</span><b>{pending}</b></div>'
        f'<div class="mka-kpi progress"><span>In Progress</span><b>{progress}</b></div>'
        f'<div class="mka-kpi resolved"><span>Resolved</span><b>{resolved}</b></div>'
        f'<div class="mka-kpi donut">{_donut_svg(rate)}<div><b>{rate}%</b><span>Completion<br>Rate</span></div></div>'
        "</div>"
    )


def _trend_points(records: list[dict], days: int = 7) -> tuple[list[tuple[str, int]], int]:
    today = datetime.now(IST).date()
    counts: Counter = Counter(r["_created_at"].date() for r in records if r["_created_at"] is not None)
    points = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        points.append((day.strftime("%d %b"), counts.get(day, 0)))
    undated = sum(1 for r in records if r["_created_at"] is None)
    return points, undated


def _panel_title(icon: str, title: str, badge: str = "", badge_class: str = "") -> str:
    badge_html = f'<span class="mka-badge {badge_class}"><i></i>{_esc(badge)}</span>' if badge else ""
    return f'<div class="mka-panel-title"><span>{icon} {_esc(title)}</span>{badge_html}</div>'


# --------------------------------------------------------------------------
# CSS
# --------------------------------------------------------------------------

_BASE_CSS = """
<style>
.mka-panel-title{display:flex;align-items:center;justify-content:space-between;gap:12px;color:#fff;
  font-size:clamp(21px,2.6vw,30px);font-weight:800;margin:4px 0 12px;text-shadow:0 2px 8px rgba(0,0,0,.6)}
.mka-badge{display:inline-flex;align-items:center;gap:7px;background:rgba(255,255,255,.14);color:#fff;
  border:1px solid rgba(255,255,255,.25);border-radius:999px;padding:5px 13px;font-size:13px;font-weight:600;text-shadow:none}
.mka-badge i{width:9px;height:9px;border-radius:50%;background:#f5a524;display:inline-block}
.mka-badge.locked i{background:#ef4444}
.mka-sheet{background:#f4f7fb;color:#0f172a;border-radius:16px;padding:16px;box-shadow:0 12px 34px rgba(0,0,0,.35);margin-bottom:16px}
.mka-kpis{display:grid;grid-template-columns:repeat(4,1fr) 1.45fr;gap:12px;margin-bottom:14px}
.mka-kpi{background:#fff;border-radius:14px;padding:14px 16px;box-shadow:0 2px 8px rgba(15,23,42,.08);display:flex;flex-direction:column;gap:4px}
.mka-kpi span{font-size:13px;color:#475569}
.mka-kpi b{font-size:34px;line-height:1.1;color:#0f172a}
.mka-kpi.pending{background:#fee2e2}.mka-kpi.progress{background:#fdf0cf}.mka-kpi.resolved{background:#dcf3e1}
.mka-kpi.donut{flex-direction:row;align-items:center;gap:12px}
.mka-kpi.donut div{display:flex;flex-direction:column}
.mka-kpi.donut b{font-size:28px}
.mka-grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.mka-card{background:#fff;color:#0f172a;border-radius:14px;padding:14px 16px;box-shadow:0 2px 8px rgba(15,23,42,.08)}
.mka-card-head{display:flex;align-items:center;justify-content:space-between;font-weight:700;font-size:15px;margin-bottom:6px;color:#0f172a}
.mka-card-head small{font-weight:600;font-size:11px;color:#475569;background:#eef2f7;border-radius:6px;padding:3px 8px}
.mka-empty-chart{height:200px;display:flex;align-items:center;justify-content:center;color:#64748b;font-size:14px}
.mka-note{color:#64748b;font-size:12px;margin-top:8px}
.mka-tablewrap{overflow:auto;max-height:520px;border-radius:12px;background:#fff;box-shadow:0 2px 8px rgba(15,23,42,.1)}
.mka-table{width:100%;border-collapse:collapse;font-size:13px;color:#0f172a;margin:0}
.mka-table th{position:sticky;top:0;background:#f1f5f9;text-align:left;padding:9px 10px;font-weight:700;color:#334155;white-space:nowrap;border:0}
.mka-table td{padding:9px 10px;border:0;border-top:1px solid #eef2f7;vertical-align:top;background:#fff;color:#0f172a}
.mka-table td.id{font-weight:700;white-space:nowrap}
.mka-table td.muted,.mka-table small{color:#64748b}
.mka-table small{display:block;font-size:11px;font-weight:400}
.mka-pill{display:inline-block;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:700;white-space:nowrap}
.mka-pill.pending{background:#fee2e2;color:#b91c1c}.mka-pill.submitted{background:#dbeafe;color:#1d4ed8}.mka-pill.progress{background:#fef3c7;color:#b45309}
.mka-pill.resolved{background:#dcfce7;color:#15803d}.mka-pill.other{background:#e2e8f0;color:#475569}
.mka-legend{display:flex;flex-wrap:wrap;gap:14px;color:#e6eefb;font-size:13px;margin:4px 0 8px}
.mka-legend i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px}
.mka-section{color:#fff;font-size:20px;font-weight:800;margin:18px 0 8px;text-shadow:0 2px 8px rgba(0,0,0,.6)}
.mka-hero-noti{background:rgba(17,24,39,0.86);border:2px solid #86efac;box-shadow:0 0 22px rgba(134,239,172,0.35),0 12px 28px rgba(0,0,0,0.45);border-radius:20px;padding:18px 20px;margin:14px auto 10px auto;max-width:680px;color:#ffffff}
.mka-hero-noti-title{font-size:20px;font-weight:800;margin-bottom:8px;display:flex;align-items:center;gap:8px}
.mka-hero-noti-sub{font-size:15px;color:#e2e8f0;margin-bottom:10px}
.mka-hero-track{width:100%;height:12px;background:#e5e7eb;border-radius:999px;overflow:hidden;margin-bottom:12px}
.mka-hero-fill{height:100%;background:#4ade80;border-radius:999px}

/* High-contrast page headers, location banner, text & labels */
.mka-page-header h1{color:#ffffff !important;-webkit-text-fill-color:#ffffff !important;font-weight:900 !important;text-shadow:0 2px 10px rgba(0,0,0,0.9) !important;margin-bottom:4px !important;}
.mka-page-sub{color:#f8fafc !important;-webkit-text-fill-color:#f8fafc !important;font-size:15px !important;font-weight:600 !important;text-shadow:0 1px 6px rgba(0,0,0,0.9) !important;margin-bottom:14px !important;}
.mka-loc-banner{display:flex;align-items:center;gap:8px;background:#09192f !important;border:1px solid #4ade80 !important;border-left:5px solid #4ade80 !important;border-radius:12px !important;padding:11px 16px !important;margin:10px 0 14px 0 !important;color:#ffffff !important;-webkit-text-fill-color:#ffffff !important;font-size:15px !important;font-weight:700 !important;box-shadow:0 6px 18px rgba(0,0,0,0.4) !important;opacity:1 !important;}
.mka-loc-banner .mka-loc-place{color:#86efac !important;-webkit-text-fill-color:#86efac !important;font-weight:800 !important;}
.mka-loc-banner .mka-loc-coords{color:#f8fafc !important;-webkit-text-fill-color:#f8fafc !important;font-weight:600 !important;}
.mka-loc-banner.info{border-color:#60a5fa !important;border-left-color:#60a5fa !important;}
.mka-track-card{background:#09192f !important;border:1px solid rgba(197,228,255,0.55) !important;border-radius:16px !important;padding:18px 20px !important;margin-top:14px !important;color:#ffffff !important;box-shadow:0 8px 24px rgba(0,0,0,0.45) !important;}
.mka-track-row{font-size:15px;line-height:1.6;margin:6px 0;color:#ffffff !important;-webkit-text-fill-color:#ffffff !important;}
.mka-track-row b{color:#93c5fd !important;-webkit-text-fill-color:#93c5fd !important;}
.mka-track-notes{margin-top:10px;padding:10px 14px;border-radius:10px;background:#153258 !important;border-left:4px solid #60a5fa !important;color:#ffffff !important;-webkit-text-fill-color:#ffffff !important;font-size:14px;}

/* Solid dark card for voice block & crisp text even without selection */
.stVerticalBlockBorderWrapper,
[data-testid="stVerticalBlockBorderWrapper"],
.stVerticalBlockBorderWrapper > div,
[data-testid="stVerticalBlockBorderWrapper"] > div {
    background-color: #09192f !important;
    border-radius: 16px !important;
    border-color: rgba(197, 228, 255, 0.55) !important;
    opacity: 1 !important;
}

.stVerticalBlockBorderWrapper :is(h1, h2, h3, h4, p, span, label, div, small, a),
[data-testid="stVerticalBlockBorderWrapper"] :is(h1, h2, h3, h4, p, span, label, div, small, a),
[data-testid="stExpander"] :is(h1, h2, h3, h4, p, span, label, div, small, a, summary) {
    color: #ffffff !important;
    -webkit-text-fill-color: #ffffff !important;
    opacity: 1 !important;
    mix-blend-mode: normal !important;
}

.stVerticalBlockBorderWrapper [data-testid="stCaptionContainer"] *,
[data-testid="stVerticalBlockBorderWrapper"] [data-testid="stCaptionContainer"] *,
[data-testid="stCaptionContainer"] *,
.stCaption * {
    color: #e2e8f0 !important;
    -webkit-text-fill-color: #e2e8f0 !important;
    opacity: 1 !important;
    text-shadow: 0 1px 4px rgba(0, 0, 0, 0.85) !important;
}

/* Radio buttons & labels */
div[role="radiogroup"] label,
div[role="radiogroup"] label *,
[data-testid="stRadio"] label,
[data-testid="stRadio"] label * {
    color: #ffffff !important;
    -webkit-text-fill-color: #ffffff !important;
    opacity: 1 !important;
    font-weight: 600 !important;
}

/* Expander container */
[data-testid="stExpander"],
[data-testid="stExpander"] details,
[data-testid="stExpander"] summary,
[data-testid="stExpander"] [data-testid="stExpanderDetails"] {
    background-color: #0e2442 !important;
    border-color: rgba(197, 228, 255, 0.4) !important;
    opacity: 1 !important;
}

/* Form field labels & markdown text */
[data-testid="stWidgetLabel"],
[data-testid="stWidgetLabel"] *,
.stWidgetLabel,
.stWidgetLabel * {
    color: #ffffff !important;
    -webkit-text-fill-color: #ffffff !important;
    opacity: 1 !important;
    font-weight: 600 !important;
    text-shadow: 0 1px 5px rgba(0, 0, 0, 0.85) !important;
}
[data-testid="stMarkdownContainer"] p,
[data-testid="stMarkdownContainer"] li,
[data-testid="stMarkdownContainer"] span {
    color: #f8fafc;
}
/* Light-mode readability fix: override the dark-mode text styles above. */
/* Streamlit may place the active theme attribute on html or body. */
:where(html, body)[data-theme="light"] .mka-page-header h1,
:where(html, body)[data-theme="light"] .mka-panel-title,
:where(html, body)[data-theme="light"] .mka-section,
:where(html, body)[data-theme="light"] .mka-page-sub {
    color: #172033 !important;
    -webkit-text-fill-color: #172033 !important;
    text-shadow: none !important;
}
:where(html, body)[data-theme="light"] .stVerticalBlockBorderWrapper,
:where(html, body)[data-theme="light"] [data-testid="stVerticalBlockBorderWrapper"],
:where(html, body)[data-theme="light"] .stVerticalBlockBorderWrapper > div,
:where(html, body)[data-theme="light"] [data-testid="stVerticalBlockBorderWrapper"] > div {
    background-color: rgba(255,255,255,0.97) !important;
    border-color: rgba(71,85,105,0.28) !important;
}
:where(html, body)[data-theme="light"] .stVerticalBlockBorderWrapper :is(h1,h2,h3,h4,p,span,label,div,small,a),
:where(html, body)[data-theme="light"] [data-testid="stVerticalBlockBorderWrapper"] :is(h1,h2,h3,h4,p,span,label,div,small,a),
:where(html, body)[data-theme="light"] [data-testid="stExpander"] :is(h1,h2,h3,h4,p,span,label,div,small,a,summary),
:where(html, body)[data-theme="light"] [data-testid="stWidgetLabel"],
:where(html, body)[data-theme="light"] [data-testid="stWidgetLabel"] *,
:where(html, body)[data-theme="light"] .stWidgetLabel,
:where(html, body)[data-theme="light"] .stWidgetLabel *,
:where(html, body)[data-theme="light"] div[role="radiogroup"] label,
:where(html, body)[data-theme="light"] div[role="radiogroup"] label *,
:where(html, body)[data-theme="light"] [data-testid="stRadio"] label,
:where(html, body)[data-theme="light"] [data-testid="stRadio"] label *,
:where(html, body)[data-theme="light"] [data-testid="stMarkdownContainer"] p,
:where(html, body)[data-theme="light"] [data-testid="stMarkdownContainer"] li,
:where(html, body)[data-theme="light"] [data-testid="stMarkdownContainer"] span {
    color: #172033 !important;
    -webkit-text-fill-color: #172033 !important;
    text-shadow: none !important;
}
:where(html, body)[data-theme="light"] [data-testid="stCaptionContainer"] *,
:where(html, body)[data-theme="light"] .stCaption * {
    color: #475569 !important;
    -webkit-text-fill-color: #475569 !important;
    text-shadow: none !important;
}
:where(html, body)[data-theme="light"] [data-testid="stExpander"],
:where(html, body)[data-theme="light"] [data-testid="stExpander"] details,
:where(html, body)[data-theme="light"] [data-testid="stExpander"] summary,
:where(html, body)[data-theme="light"] [data-testid="stExpander"] [data-testid="stExpanderDetails"] {
    background-color: #f8fafc !important;
    border-color: rgba(71,85,105,0.28) !important;
}
:where(html, body)[data-theme="light"] .mka-loc-banner,
:where(html, body)[data-theme="light"] .mka-track-card {
    background: #f8fafc !important;
    color: #172033 !important;
    -webkit-text-fill-color: #172033 !important;
    border-color: #64748b !important;
    box-shadow: 0 2px 8px rgba(15,23,42,0.10) !important;
}
:where(html, body)[data-theme="light"] .mka-loc-banner *,
:where(html, body)[data-theme="light"] .mka-track-card * {
    color: #172033 !important;
    -webkit-text-fill-color: #172033 !important;
    text-shadow: none !important;
}

/* Required-field label with red star */
.mka-req-label{font-size:14px;font-weight:600;margin:0 0 4px 0;color:#ffffff;text-shadow:0 1px 5px rgba(0,0,0,0.85)}
html body [data-testid="stMarkdownContainer"] span.mka-req{color:#ef4444 !important;-webkit-text-fill-color:#ef4444 !important;font-weight:900;text-shadow:none !important}
:where(html, body)[data-theme="light"] .mka-req-label{color:#172033;text-shadow:none}

/* Alert boxes: always a dark card with white text, in light and dark mode. */
html body [data-testid="stAlert"],
html body [data-testid="stAlertContainer"] {
    background-color: #0e2442 !important;
    border: 1px solid rgba(197, 228, 255, 0.45) !important;
    border-radius: 12px !important;
    opacity: 1 !important;
}
html body [data-testid="stAlert"] [data-testid="stMarkdownContainer"] :is(p, span, li, strong, b, div),
html body [data-testid="stAlert"] :is(p, span, div, svg) {
    color: #ffffff !important;
    -webkit-text-fill-color: #ffffff !important;
    opacity: 1 !important;
    text-shadow: none !important;
}

@media (max-width:900px){.mka-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.mka-kpi.donut{grid-column:1/-1}.mka-grid2{grid-template-columns:1fr}}
/* ---- Dark glass theme: admin dashboard, tables, notifications, timeline ----
   "html body" + !important so the light-mode text rules above cannot turn
   this text dark on a dark card. */
html body .mka-sheet{background:rgba(9,25,47,.72) !important;border:1px solid rgba(197,228,255,.22);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}
html body .mka-sheet .mka-kpi,html body .mka-card{background:rgba(255,255,255,.06) !important;border:1px solid rgba(255,255,255,.10);box-shadow:none}
html body .mka-sheet .mka-kpi.pending{background:rgba(239,68,68,.16) !important;border-color:rgba(239,68,68,.35)}
html body .mka-sheet .mka-kpi.progress{background:rgba(245,158,11,.16) !important;border-color:rgba(245,158,11,.35)}
html body .mka-sheet .mka-kpi.resolved{background:rgba(34,197,94,.16) !important;border-color:rgba(34,197,94,.35)}
html body .mka-sheet .mka-kpi span,html body .mka-sheet .mka-note{color:#cbd5e1 !important;-webkit-text-fill-color:#cbd5e1 !important;text-shadow:none !important;font-weight:600}
html body .mka-sheet .mka-kpi b,html body .mka-card .mka-card-head,html body .mka-card .mka-card-head span{color:#ffffff !important;-webkit-text-fill-color:#ffffff !important;text-shadow:none !important}
html body .mka-card .mka-card-head small{background:rgba(255,255,255,.10) !important;color:#cbd5e1 !important;-webkit-text-fill-color:#cbd5e1 !important}
html body .mka-card{color:#e2e8f0}
html body .mka-card :is(div,b){color:inherit}
html body .mka-sheet .mka-empty-chart{color:#94a3b8 !important;-webkit-text-fill-color:#94a3b8 !important}
html body .mka-noti-panel{margin:10px 0 14px 0;background:rgba(9,25,47,.92) !important}
html body .mka-tablewrap{background:rgba(9,25,47,.80) !important;border:1px solid rgba(197,228,255,.22);box-shadow:0 8px 24px rgba(0,0,0,.35);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}
html body .mka-table th{background:#0e2442 !important;color:#93c5fd !important;-webkit-text-fill-color:#93c5fd !important;text-shadow:none !important}
html body .mka-table td{background:transparent !important;border-top:1px solid rgba(255,255,255,.08) !important;color:#f1f5f9 !important;-webkit-text-fill-color:#f1f5f9 !important;text-shadow:none !important}
html body .mka-table tr:hover td{background:rgba(255,255,255,.05) !important}
html body .mka-table td.muted,html body .mka-table small{color:#94a3b8 !important;-webkit-text-fill-color:#94a3b8 !important}
html body .mka-table .mka-pill.pending{background:rgba(239,68,68,.18);color:#fca5a5 !important;-webkit-text-fill-color:#fca5a5 !important}
html body .mka-table .mka-pill.submitted{background:rgba(59,130,246,.20);color:#93c5fd !important;-webkit-text-fill-color:#93c5fd !important}
html body .mka-table .mka-pill.progress{background:rgba(245,158,11,.20);color:#fcd34d !important;-webkit-text-fill-color:#fcd34d !important}
html body .mka-table .mka-pill.resolved{background:rgba(34,197,94,.20);color:#86efac !important;-webkit-text-fill-color:#86efac !important}
/* Big Tracking ID after submitting */
.mka-id-box{background:#09192f;border:2px dashed #4ade80;border-radius:16px;padding:16px;margin:10px 0;text-align:center;display:flex;flex-direction:column;gap:6px}
html body .mka-id-box b{font-size:34px;letter-spacing:2px;color:#86efac !important;-webkit-text-fill-color:#86efac !important}
html body .mka-id-box small{font-size:13px;color:#e2e8f0 !important;-webkit-text-fill-color:#e2e8f0 !important}
/* Track page timeline */
.mka-timeline{display:flex;align-items:flex-start;margin:6px 0 16px}
.mka-tl-step{display:flex;flex-direction:column;align-items:center;gap:4px;min-width:84px;text-align:center}
.mka-tl-dot{width:40px;height:40px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:18px;background:rgba(255,255,255,.08);border:2px solid rgba(255,255,255,.2)}
.mka-tl-step.done .mka-tl-dot{background:rgba(34,197,94,.22);border-color:#4ade80}
.mka-tl-step.current .mka-tl-dot{background:rgba(96,165,250,.25);border-color:#60a5fa;box-shadow:0 0 0 4px rgba(96,165,250,.18)}
html body .mka-tl-step b{font-size:13px;color:#ffffff !important;-webkit-text-fill-color:#ffffff !important}
html body .mka-tl-step.todo b{color:#94a3b8 !important;-webkit-text-fill-color:#94a3b8 !important}
html body .mka-tl-step small{font-size:11px;color:#cbd5e1 !important;-webkit-text-fill-color:#cbd5e1 !important}
.mka-tl-line{flex:1;height:3px;margin-top:19px;background:rgba(255,255,255,.15);border-radius:2px}
.mka-tl-line.done{background:#4ade80}
</style>
"""

_LOGIN_CSS = """
<style>

/* Sunset background area */
.st-key-mka_login_scene {
    background:
        linear-gradient(
            rgba(8, 27, 48, 0.10),
            rgba(8, 27, 48, 0.20)
        ),
        url("https://images.unsplash.com/photo-1500382017468-9049fed747ef?auto=format&fit=crop&w=1800&q=85");

    background-size: cover;
    background-position: center;
    background-repeat: no-repeat;

    border: 1px solid rgba(255,255,255,0.35);
    border-radius: 16px;

    padding: 34px 16px;
    min-height: 420px;

    display: flex;
    align-items: center;
    justify-content: center;
}

/* Admin heading */
.mka-panel-title {
    background: linear-gradient(
        100deg,
        #092b49,
        #173b5c
    );

    border: 1px solid rgba(255,255,255,0.2);
    border-radius: 12px;

    padding: 15px 24px;
    margin: 0 0 14px;
    min-height: 58px;
}

/* Responsive */
@media(max-width: 600px) {

    .st-key-mka_login_scene {
        padding: 20px 8px;
        min-height: 380px;
    }

}

</style>
"""


# --------------------------------------------------------------------------
# Dark / Light theme
#
# Dark is the original look (default). Light mode is a second stylesheet that
# is injected AFTER the dark one by _inject(), so every page gets it
# automatically. The choice lives in st.session_state["mka_theme_dark"].
# --------------------------------------------------------------------------

_LIGHT_CSS = """
<style>
/* ================= LIGHT MODE ================= */
html body .stApp,
html body [data-testid="stAppViewContainer"],
html body [data-testid="stMain"]{
  background:linear-gradient(180deg,#f5f9ff 0%,#dfeaf7 100%) !important;
  background-attachment:fixed !important;
}
html body [data-testid="stHeader"]{background:transparent !important}

/* Default text everywhere: dark. Pills and buttons keep their own colours. */
:where(html body .stApp) :is(h1,h2,h3,h4,h5,h6,p,li,label,span,div,b,strong,small,summary,a):not(.mka-pill):not(button *){
  color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;text-shadow:none !important;
}

/* Page headers and section titles */
html body .stApp .mka-page-header h1{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;text-shadow:none !important}
html body .stApp .mka-page-sub{color:#334155 !important;-webkit-text-fill-color:#334155 !important;text-shadow:none !important}
html body .mka-panel-title{color:#0f172a !important;text-shadow:none !important;background:#ffffff !important;border:1px solid #cbd5e1 !important;border-radius:12px;box-shadow:0 2px 8px rgba(15,23,42,.08)}
html body .mka-badge{background:#e2e8f0 !important;color:#0f172a !important;border:1px solid #cbd5e1 !important}
html body .mka-section{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;text-shadow:none !important}
html body .mka-legend,html body .mka-legend span{color:#1e293b !important;-webkit-text-fill-color:#1e293b !important}

/* KPI cards, charts, cards */
html body .mka-sheet{background:#ffffff !important;border:1px solid #cbd5e1;box-shadow:0 6px 20px rgba(15,23,42,.10);backdrop-filter:none;-webkit-backdrop-filter:none}
html body .mka-sheet .mka-kpi,html body .mka-card{background:#ffffff !important;border:1px solid #cbd5e1;box-shadow:0 1px 4px rgba(15,23,42,.06)}
html body .mka-sheet .mka-kpi.pending{background:#fee2e2 !important;border-color:#fca5a5}
html body .mka-sheet .mka-kpi.progress{background:#fef3c7 !important;border-color:#fcd34d}
html body .mka-sheet .mka-kpi.resolved{background:#dcfce7 !important;border-color:#86efac}
html body .mka-card div,html body .mka-card b{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-card-head{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-sheet .mka-kpi span,html body .mka-sheet .mka-note{color:#475569 !important;-webkit-text-fill-color:#475569 !important}
html body .mka-sheet .mka-kpi b,html body .mka-card .mka-card-head span{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-card .mka-card-head small{background:#e2e8f0 !important;color:#475569 !important;-webkit-text-fill-color:#475569 !important}
html body .mka-sheet .mka-empty-chart{color:#64748b !important;-webkit-text-fill-color:#64748b !important}
html body .mka-card svg text,html body .mka-kpi svg text{fill:#334155 !important}
html body .mka-card svg line{stroke:rgba(15,23,42,.14) !important}
html body .mka-card svg circle[fill="#0b1a30"]{fill:#ffffff !important}
html body .mka-kpi svg circle[stroke^="rgba(255"]{stroke:rgba(15,23,42,.15) !important}

/* Home page "Completed Work" card */
html body .mka-hero-noti{background:#ffffff !important;border:2px solid #16a34a !important;box-shadow:0 6px 20px rgba(15,23,42,.12) !important;color:#0f172a !important}
html body .mka-hero-noti div{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-hero-noti .mka-hero-noti-sub{color:#334155 !important;-webkit-text-fill-color:#334155 !important}

/* Admin notifications panel */
html body .mka-noti-panel{background:#ffffff !important}
html body .mka-noti-panel div[style*="background"]{background:#f1f5f9 !important}
html body .mka-noti-panel div[style*="fde68a"]{color:#b45309 !important;-webkit-text-fill-color:#b45309 !important}
html body .mka-noti-panel span:not(.mka-pill){color:#475569 !important;-webkit-text-fill-color:#475569 !important}

/* Tables */
html body .mka-tablewrap{background:#ffffff !important;border:1px solid #cbd5e1;box-shadow:0 4px 14px rgba(15,23,42,.08);backdrop-filter:none;-webkit-backdrop-filter:none}
html body .mka-table th{background:#e2e8f0 !important;color:#1e3a8a !important;-webkit-text-fill-color:#1e3a8a !important}
html body .mka-table td{background:transparent !important;border-top:1px solid #e2e8f0 !important;color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-table tr:hover td{background:#f1f5f9 !important}
html body .mka-table td.muted,html body .mka-table small{color:#64748b !important;-webkit-text-fill-color:#64748b !important}
html body .mka-table .mka-pill.pending{background:#fee2e2;color:#b91c1c !important;-webkit-text-fill-color:#b91c1c !important}
html body .mka-table .mka-pill.submitted{background:#dbeafe;color:#1d4ed8 !important;-webkit-text-fill-color:#1d4ed8 !important}
html body .mka-table .mka-pill.progress{background:#fef3c7;color:#b45309 !important;-webkit-text-fill-color:#b45309 !important}
html body .mka-table .mka-pill.resolved{background:#dcfce7;color:#15803d !important;-webkit-text-fill-color:#15803d !important}

/* Banners, tracking card, timeline, tracking ID box */
html body .mka-loc-banner{background:#ffffff !important;border:1px solid #16a34a !important;border-left:5px solid #16a34a !important;color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;box-shadow:0 2px 8px rgba(15,23,42,.10) !important}
html body .mka-loc-banner.info{border-color:#2563eb !important;border-left-color:#2563eb !important}
html body .mka-loc-banner .mka-loc-place{color:#15803d !important;-webkit-text-fill-color:#15803d !important}
html body .mka-loc-banner .mka-loc-coords{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-track-card{background:#ffffff !important;border:1px solid #cbd5e1 !important;box-shadow:0 6px 18px rgba(15,23,42,.10) !important;color:#0f172a !important}
html body .mka-track-card .mka-track-row{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-track-card .mka-track-row b,html body .mka-track-card .mka-track-notes b{color:#1d4ed8 !important;-webkit-text-fill-color:#1d4ed8 !important}
html body .mka-track-card .mka-track-notes{background:#e0ecff !important;border-left:4px solid #2563eb !important;color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-track-card > div:first-child > span:first-child{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-tl-step b{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .mka-tl-step.todo b{color:#64748b !important;-webkit-text-fill-color:#64748b !important}
html body .mka-tl-step small{color:#475569 !important;-webkit-text-fill-color:#475569 !important}
html body .mka-tl-dot{background:#eef2f7;border-color:#cbd5e1}
html body .mka-tl-step.done .mka-tl-dot{background:#dcfce7;border-color:#16a34a}
html body .mka-tl-step.current .mka-tl-dot{background:#dbeafe;border-color:#2563eb;box-shadow:0 0 0 4px rgba(37,99,235,.15)}
html body .mka-tl-line{background:#cbd5e1}
html body .mka-tl-line.done{background:#16a34a}
html body .mka-id-box{background:#ffffff;border:2px dashed #16a34a}
html body .mka-id-box b{color:#15803d !important;-webkit-text-fill-color:#15803d !important}
html body .mka-id-box small{color:#334155 !important;-webkit-text-fill-color:#334155 !important}

/* Streamlit containers, expanders, labels, captions, alerts, inputs */
html body .stVerticalBlockBorderWrapper,
html body [data-testid="stVerticalBlockBorderWrapper"],
html body .stVerticalBlockBorderWrapper > div,
html body [data-testid="stVerticalBlockBorderWrapper"] > div{background-color:#ffffff !important;border-color:#cbd5e1 !important}
html body [data-testid="stVerticalBlockBorderWrapper"] :is(h1,h2,h3,h4,p,span,label,div,small,a):not(button *),
html body [data-testid="stExpander"] :is(h1,h2,h3,h4,p,span,label,div,small,a,summary):not(button *){
  color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;text-shadow:none !important}
html body [data-testid="stExpander"],
html body [data-testid="stExpander"] details,
html body [data-testid="stExpander"] summary,
html body [data-testid="stExpander"] [data-testid="stExpanderDetails"]{background-color:#f8fafc !important;border-color:#cbd5e1 !important}
html body [data-testid="stCaptionContainer"] *,html body .stCaption *{color:#475569 !important;-webkit-text-fill-color:#475569 !important;text-shadow:none !important}
html body [data-testid="stWidgetLabel"],html body [data-testid="stWidgetLabel"] *,
html body div[role="radiogroup"] label,html body div[role="radiogroup"] label *,
html body [data-testid="stRadio"] label,html body [data-testid="stRadio"] label *,
html body [data-testid="stToggle"] label *,html body [data-testid="stCheckbox"] label *{color:#0f172a !important;-webkit-text-fill-color:#0f172a !important;text-shadow:none !important}
html body .mka-req-label{color:#0f172a !important;text-shadow:none !important}
html body [data-testid="stAlert"],html body [data-testid="stAlertContainer"]{background-color:#eff6ff !important;border:1px solid #93c5fd !important}
html body [data-testid="stAlert"] [data-testid="stMarkdownContainer"] :is(p,span,li,strong,b,div),
html body [data-testid="stAlert"] :is(p,span,div,svg){color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
html body .stApp :is(input,textarea){background-color:#ffffff !important;color:#0f172a !important;-webkit-text-fill-color:#0f172a !important}
</style>
"""


def is_dark_mode() -> bool:
    """True for dark mode (the default)."""
    return bool(st.session_state.get("mka_theme_dark", True))


def _theme_css() -> str:
    return "" if is_dark_mode() else _LIGHT_CSS


def _sync_theme() -> None:
    st.session_state["mka_theme_dark"] = bool(st.session_state.get("mka_dark_toggle", True))


def render_theme_toggle() -> None:
    """Dark / Light switch. Call once in app.py, near the top of every page run."""
    st.session_state.setdefault("mka_theme_dark", True)
    _, right = st.columns([5, 1.6])
    with right:
        st.toggle(
            "🌙 Dark mode",
            value=st.session_state["mka_theme_dark"],
            key="mka_dark_toggle",
            on_change=_sync_theme,
            help="Turn off for light mode",
        )
    _inject()


def _inject(*css: str) -> None:
    payload = "".join(css) + _theme_css()
    if payload:
        st.markdown(payload, unsafe_allow_html=True)


# --------------------------------------------------------------------------
# Completed Work banner (Home page)
# --------------------------------------------------------------------------


def render_notifications_banner() -> None:
    """Renders the Completed Work card above the proverb."""
    _inject(_BASE_CSS)
    raw_rows, _ = fetch_complaints() if database_configured() else ([], None)
    records = [normalise_record(r) for r in (raw_rows or [])]
    total = len(records)
    resolved_rows = [r for r in records if r["_bucket"] == "Resolved"]
    resolved_count = len(resolved_rows)
    pct = int(round((resolved_count / total) * 100)) if total > 0 else 0

    if resolved_rows:
        lines_html = "".join(
            f"<div style='font-size:14px;line-height:1.45;margin:6px 0;color:#f1f5f9;'>"
            f"- <b>Resolved:</b> {_esc(r['_category'])} ({_esc(r['_location'])}) - "
            f"{_esc(_shorten(r['_resolution_notes'] or r['_description'] or 'Completed', 65))} "
            f"- Updated {_esc(_date_label(r))}</div>"
            for r in resolved_rows[:2]
        )
    else:
        lines_html = (
            "<div style='font-size:14px;line-height:1.45;margin:6px 0;color:#cbd5e1;'>"
            "- No completed work updates recorded yet.</div>"
        )

    st.markdown(
        f"""
        <div class="mka-hero-noti">
            <div class="mka-hero-noti-title">✅ Completed Work</div>
            <div class="mka-hero-noti-sub">Progress: {resolved_count} of {total} resolved ({pct}% complete)</div>
            <div class="mka-hero-track"><div class="mka-hero-fill" style="width:{pct}%;"></div></div>
            {lines_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


# --------------------------------------------------------------------------
# Maps
# --------------------------------------------------------------------------

GESTURE_CSS = "https://unpkg.com/leaflet-gesture-handling@1.2.2/dist/leaflet-gesture-handling.min.css"
GESTURE_JS = "https://unpkg.com/leaflet-gesture-handling@1.2.2/dist/leaflet-gesture-handling.min.js"


def _new_map(location, zoom_start: int):
    """Folium map that doesn't hijack page scrolling.

    Desktop: Ctrl + scroll to zoom. Phone: two fingers to move/zoom.
    """
    m = folium.Map(location=list(location), zoom_start=zoom_start, gestureHandling=True)
    header = m.get_root().header
    header.add_child(folium.CssLink(GESTURE_CSS))
    header.add_child(folium.JavascriptLink(GESTURE_JS))
    return m


def _popup_html(record: dict, show_description: bool) -> str:
    lines = [
        f'<div style="font-family:Arial,sans-serif;font-size:13px;min-width:170px">'
        f'<b>{_esc(record["_tracking_id"])}</b><br>'
        f'{_esc(record["_category"])} | {_esc(record["_location"])}<br>'
        f'<span style="font-weight:700">{_esc(record["_status"])}</span> · {_esc(_date_label(record))}'
    ]
    if show_description and record["_description"]:
        lines.append(f'<br><span style="color:#475569">{_esc(_shorten(record["_description"], 140))}</span>')
    lines.append("</div>")
    return "".join(lines)


def show_map(rows: list[dict], height: int = 450, key: str = "complaint_map", show_description: bool = True) -> None:
    """Folium map with one pin per complaint that has valid or resolved coordinates."""
    mappable = [r for r in rows if r.get("_latitude") is not None and r.get("_longitude") is not None]
    missing = len(rows) - len(mappable)

    if folium is None or st_folium is None:
        st.info("The map library is not installed, so the map cannot be displayed.")
        return
    if not mappable:
        st.info("No complaint coordinates available to display on the map.")
        return

    shown = mappable[:MAX_MAP_MARKERS]
    complaint_map = _new_map(DEFAULT_MAP_CENTER, 11)
    for r in shown:
        status = str(r.get("_status", "")).strip().lower()
        pin_color = "blue" if status == "submitted" else BUCKET_COLORS.get(r["_bucket"], "gray")
        folium.Marker(
            location=[r["_latitude"], r["_longitude"]],
            tooltip=f'{r["_tracking_id"]} · {r["_category"]} ({r["_location"]})',
            popup=folium.Popup(_popup_html(r, show_description), max_width=280),
            icon=folium.Icon(color=pin_color, icon="info-sign"),
        ).add_to(complaint_map)

    lats = [r["_latitude"] for r in shown]
    lons = [r["_longitude"] for r in shown]
    complaint_map.fit_bounds([[min(lats), min(lons)], [max(lats), max(lons)]], padding=(30, 30), max_zoom=15)

    st_folium(
        complaint_map,
        use_container_width=True,
        height=height,
        returned_objects=[],
        key=key,
    )
    notes = []
    if len(mappable) > len(shown):
        notes.append(f"Showing the {len(shown)} most recent of {len(mappable)} located complaints.")
    if missing:
        notes.append(f"{missing} complaint(s) have no saved location and are not shown on the map.")
    if notes:
        st.caption(" ".join(notes))


def _is_mobile() -> bool:
    """True when the visitor is on a phone (laptop and desktop return False)."""
    try:
        agent = st.context.headers.get("User-Agent", "")
    except Exception:
        return False
    return bool(re.search(r"Android|iPhone|iPod|Mobile", agent, re.I))


def _map_section(rows: list[dict], height: int, key: str, show_description: bool) -> None:
    """Phone: 'Show Map' switch. Laptop: the map is always shown."""
    if _is_mobile():
        show = st.toggle("🗺️ Show Map", value=False, key=f"{key}_toggle")
    else:
        show = True
    if show:
        st.markdown(_legend_html(), unsafe_allow_html=True)
        show_map(rows, height=height, key=key, show_description=show_description)


def _legend_html() -> str:
    return (
        '<div class="mka-legend">'
        '<span><i style="background:#d33d2a"></i>Pending</span>'
        '<span><i style="background:#f69730"></i>In Progress</span>'
        '<span><i style="background:#72ad26"></i>Resolved</span>'
        '<span><i style="background:#2563eb"></i>Submitted</span></div>'
    )


# --------------------------------------------------------------------------
# Voice input (free: browser recognition + local Whisper, no API key)
# --------------------------------------------------------------------------


def _append_description(text: str) -> None:
    """Add recognised speech to the description without replacing existing text."""
    spoken = " ".join(_text(text).split())
    if not spoken:
        return
    existing = _text(st.session_state.get("mka_description"))
    st.session_state["mka_description"] = f"{existing} {spoken}" if existing else spoken


def _whisper_model_name() -> str:
    name = get_setting("WHISPER_MODEL", "tiny").lower()
    return name if name in WHISPER_MODELS else "tiny"


@st.cache_resource(show_spinner=False)
def _load_whisper_model(name: str):
    """Load the local Whisper model once per server process (CPU only).

    The model weights are downloaded for free from the Whisper release files
    the first time (the Dockerfile pre-downloads them at build time).
    """
    import whisper

    return whisper.load_model(name, device="cpu")


def _transcribe_local_whisper(audio_file, whisper_lang: str) -> str | None:
    """Transcribe a recording with Whisper running on this server.

    No OpenAI API, API key or network call is used for transcription. The
    audio is written to a temporary file that is always deleted afterwards, and
    only the resulting text is placed in the form.
    """
    if audio_file is None:
        return None

    audio_bytes = audio_file.getvalue()
    if not audio_bytes:
        st.warning("The recording is empty. Please record again.")
        return None
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        st.warning("The recording is too large. Please record a shorter message.")
        return None

    try:
        import whisper  # noqa: F401  (checks the package is installed)
    except ImportError:
        st.error("Local Whisper is not installed on the server. Add 'openai-whisper' to requirements.txt.")
        return None

    temp_path = None
    try:
        with st.spinner("Processing your voice on the server… the first time may take a minute while the model loads."):
            model = _load_whisper_model(_whisper_model_name())
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                handle.write(audio_bytes)
                temp_path = handle.name
            with _WHISPER_LOCK:
                result = model.transcribe(temp_path, language=whisper_lang, task="transcribe", fp16=False)
        transcript = _text(result.get("text") if isinstance(result, dict) else "")
        if not transcript:
            st.warning("No speech was detected. Please record again or type your complaint.")
            return None
        return transcript
    except FileNotFoundError:
        st.error("Audio processing needs ffmpeg, which was not found on the server.")
    except MemoryError:
        st.error("The server ran out of memory while processing audio. Please type your complaint instead.")
    except Exception as exc:
        # Only the error type is shown, never internal details.
        st.error(f"Voice processing failed ({type(exc).__name__}). Please try again or type your complaint.")
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
    return None


def _render_voice_input() -> None:
    """Microphone block. Must run before the description text area is created."""
    with st.container(border=True):
        st.markdown("### 🎙️ Speak your complaint")
        lang_label = st.radio(
            "Language / மொழி",
            list(VOICE_LANGUAGES),
            horizontal=True,
            key="mka_voice_lang",
        )
        lang = VOICE_LANGUAGES[lang_label]

        if speech_to_text is None:
            st.warning(
                "Browser voice input is not installed on the server (streamlit-mic-recorder). "
                "You can use the recording option below or type your complaint."
            )
        else:
            st.caption(
                "Tap the microphone, allow microphone access if asked, speak, then tap Stop. "
                "Your words are added to the Complaint Details box below."
            )
            spoken = speech_to_text(
                language=lang["browser"],
                start_prompt="🎙️ Tap to speak",
                stop_prompt="⏹️ Listening… tap to stop",
                just_once=True,
                use_container_width=True,
                key=f"mka_stt_{lang['browser']}",
            )
            if spoken:
                _append_description(spoken)
                st.success("Voice converted to text and added to Complaint Details below. You can edit it before submitting.")

        with st.expander("Voice not working? Record here and convert it on the server (local Whisper)"):
            st.caption(
                "Free local speech recognition (no API key). Tamil accuracy with the small model is limited, "
                "so please check the text before submitting."
            )
            audio_file = st.audio_input("Record your complaint", key="mka_voice_audio")
            if audio_file is not None:
                # Streamlit reruns often; only transcribe each new recording once.
                signature = hashlib.sha256(audio_file.getvalue()).hexdigest() + lang["whisper"]
                if st.session_state.get("mka_whisper_signature") != signature:
                    st.session_state["mka_whisper_signature"] = signature
                    transcript = _transcribe_local_whisper(audio_file, lang["whisper"])
                    if transcript:
                        _append_description(transcript)
                        st.success("Recording converted to text and added to Complaint Details below.")


# --------------------------------------------------------------------------
# Tamil / Tanglish -> English translation (free, no API key)
#
# Several free services are tried one after another. If every one of them is
# blocked (common on shared hosting such as Render), a small offline keyword
# translator fills the box with a rough English line that the user can edit.
# --------------------------------------------------------------------------

_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")


def _has_tamil(text: str) -> bool:
    return bool(_TAMIL_RE.search(text or ""))


def _http_json(url: str, timeout: int = 8):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (MakkalKuralAI/1.0)"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _describe_error(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    return f"HTTP {code}" if isinstance(code, int) else type(exc).__name__


def _chunk_text(text: str, limit: int = 450) -> list[str]:
    """Split text at spaces into pieces of at most `limit` bytes (MyMemory allows ~500)."""
    chunks: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if len(candidate.encode("utf-8")) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        current = word.encode("utf-8")[:limit].decode("utf-8", "ignore")
    if current:
        chunks.append(current)
    return chunks


def _src_lang(text: str) -> str:
    return "ta" if _has_tamil(text) else "auto"


def _tr_google(text: str) -> str:
    url = (
        "https://translate.googleapis.com/translate_a/single?client=gtx"
        f"&sl={_src_lang(text)}&tl=en&dt=t&q=" + quote(text)
    )
    data = _http_json(url)
    return _text("".join(p[0] for p in (data[0] or []) if p and p[0]))


def _tr_lingva(text: str) -> str:
    last: Exception | None = None
    for host in ("lingva.ml", "lingva.thedaviddelta.com"):
        try:
            data = _http_json(f"https://{host}/api/v1/{_src_lang(text)}/en/" + quote(text, safe=""))
            out = _text(data.get("translation"))
            if out:
                return out
        except Exception as exc:
            last = exc
    raise last or RuntimeError("empty")


def _tr_mymemory(text: str) -> str:
    parts: list[str] = []
    for chunk in _chunk_text(text)[:12]:
        data = _http_json(
            "https://api.mymemory.translated.net/get?q=" + quote(chunk) + "&langpair=" + quote("ta|en")
        )
        status = str(data.get("responseStatus"))
        out = _text((data.get("responseData") or {}).get("translatedText"))
        if status != "200" or not out or out.upper().startswith("MYMEMORY WARNING"):
            raise RuntimeError(f"status {status}")
        parts.append(out)
    return " ".join(parts)


def _tr_deep_translator(text: str) -> str:
    from deep_translator import GoogleTranslator

    return _text(GoogleTranslator(source="auto", target="en").translate(text))


# ---- Offline fallback: rough English for the most common complaints ----
_TOPICS = [
    (("குடிநீர்", "kudineer", "drinking water"), "Drinking water"),
    (("தண்ணி", "தண்ணீர்", "thanni", "thanneer", "water"), "Water"),
    (("மின்சாரம்", "கரண்ட்", "கரெண்ட்", "current", "power"), "Electricity"),
    (("ரோடு", "சாலை", "road", "குழி", "pallam", "பள்ளம்"), "Road"),
    (("குப்பை", "kuppai", "garbage"), "Garbage collection"),
    (("சாக்கடை", "கழிவுநீர்", "drain", "sakkadai", "saakadai"), "Drainage / sewage"),
    (("விளக்கு", "vilakku", "street light", "light"), "Street light"),
    (("பேருந்து", "பஸ்", "bus"), "Bus service"),
    (("மருத்துவ", "ஆஸ்பத்திரி", "hospital"), "Hospital / healthcare"),
]
_PROBLEMS = [
    (("வரல", "வரலை", "வரவில்லை", "varala", "varla", "varavillai"), "is not coming"),
    (("இல்ல", "இல்லை", "illa", "illai"), "is not available"),
    (("உடைஞ்சு", "உடைந்த", "odanju", "udanju"), "is broken"),
    (("தேங்கி", "நிரம்பி", "overflow"), "is overflowing / stagnating"),
    (("எரியல", "எரியவில்லை", "eriyala", "eriyavillai"), "is not working"),
    (("மோசம்", "mosama", "bad"), "is in very bad condition"),
]


def _rule_based_translation(text: str) -> str | None:
    """Very rough offline English for common complaints; None if nothing matches."""
    low = _text(text).casefold()
    topic = next((name for keys, name in _TOPICS if any(k in low for k in keys)), None)
    problem = next((name for keys, name in _PROBLEMS if any(k in low for k in keys)), None)
    if not topic:
        return None
    place = "in our village" if any(k in low for k in ("ஊர்", "ooru", "oorla", "oor ")) else "in our area"
    return f"{topic} {problem or 'problem'} {place}."


@st.cache_data(ttl=3600, show_spinner=False, max_entries=256)
def _translate_cached(text: str) -> str:
    """Raises on failure so a failed attempt is never cached."""
    text = text[:4500]
    problems: list[str] = []
    for name, fn in (
        ("Google", _tr_google),
        ("Lingva", _tr_lingva),
        ("MyMemory", _tr_mymemory),
        ("deep_translator", _tr_deep_translator),
    ):
        try:
            result = fn(text)
            if result and not _has_tamil(result):
                return result
            problems.append(f"{name}: empty/untranslated")
        except Exception as exc:
            problems.append(f"{name}: {_describe_error(exc)}")
    raise RuntimeError("; ".join(problems))


def _translate_to_english(text: str) -> str | None:
    """English version of Tamil / mixed Tamil-English text, or None if unavailable."""
    cleaned = _text(text)
    if not cleaned:
        return None
    try:
        result = _translate_cached(cleaned)
        st.session_state.pop("mka_translate_error", None)
        return result
    except Exception as exc:
        st.session_state["mka_translate_error"] = str(exc)[:220] or type(exc).__name__
        # Last resort: rough offline translation, editable by the user.
        return _rule_based_translation(cleaned)


PENDING_PREFIX = "[Translation pending] "

# Tamil words typed in English letters. One STRONG word is enough.
_STRONG = {
    "illa", "illai", "illae", "varala", "varla", "varavillai", "iruku", "irukku",
    "irukkirathu", "thanni", "thanneer", "kuppai", "saakadai", "sakkadai",
    "romba", "pannunga", "pannala", "eriyala", "eriyavillai",
    "odanju", "udanju", "aaguthu", "aagudhu", "pakkathula", "enga", "engal",
}
# These can also be parts of names, so two different ones are needed.
_WEEK = {
    "theru", "veedu", "veetla", "naal", "naala", "vilakku", "mosama",
    "pochu", "aachu", "seri", "la", "oru", "rendu", "moonu", "vandi",
}


def looks_tanglish(text: str) -> bool:
    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    return bool(words & _STRONG) or len(words & _WEEK) >= 2


def detect_language(text: str) -> str:
    """'ta' (Tamil script), 'ta-Latn' (Tanglish) or 'en' (everything else)."""
    if _has_tamil(text):
        return "ta"
    return "ta-Latn" if looks_tanglish(text) else "en"


def is_good_english(result: str | None, source: str) -> bool:
    """Reject empty, untranslated or still-Tamil results."""
    if not result or not result.strip() or _has_tamil(result):
        return False
    if " ".join(result.split()).casefold() == " ".join(source.split()).casefold():
        return False
    return not looks_tanglish(result)


def render_english_review(text: str, translate) -> str:
    """Show an editable English box for Tamil / Tanglish text.

    `translate` is a function: text -> English string or None.
    Returns the English in the box ("" if there is none or it is not needed).
    """
    source = (text or "").strip()
    if not source or detect_language(source) == "en":
        return ""

    # One box per source text, so a changed complaint gets a fresh translation.
    key = "mka_english_" + hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    fail_key = key + "_failed"

    # Try once per text; a failure is remembered so reruns don't hit the network again.
    if not st.session_state.get(key) and not st.session_state.get(fail_key):
        result = translate(source)
        if is_good_english(result, source):
            st.session_state[key] = result.strip()
        else:
            st.session_state[fail_key] = True

    english = st.text_area(
        "🌐 English version (this is what gets saved; correct it if needed)",
        key=key,
    ).strip()

    err = st.session_state.get("mka_translate_error")
    if english and err:
        st.caption("Online translation was unavailable, so this is a rough automatic version. Please check and correct it.")
        st.caption(f"Reason: {err}")
    if not english:
        st.warning(
            "Automatic translation did not work. Type the English here, or submit "
            "now and the complaint will be marked as translation pending."
        )
        if err:
            st.caption(f"Reason: {err}")
        if st.button("🔄 Retry translation", key=key + "_retry"):
            st.session_state.pop(fail_key, None)
            _translate_cached.clear()
            st.rerun()
    return english


def prepare_for_saving(text: str, english: str) -> tuple[str, str | None, str]:
    """Return (description to save, original to keep or None, language code)."""
    original = (text or "").strip()
    language = detect_language(original)
    if language == "en":
        return original, None, language

    english = (english or "").strip()
    if english and not _has_tamil(english):
        return english, original, language
    return PENDING_PREFIX + original, original, language


def _save_original_text(tracking_id: str, original: str, language: str = "ta") -> bool:
    """Store the spoken/typed original beside the English text (needs two optional columns)."""
    try:
        client = _database.get_supabase_client()
        if client is None:
            return False
        table = getattr(_database, "TABLE_NAME", "complaints")
        client.table(table).update(
            {"description_original": original, "original_language": language}
        ).eq("tracking_id", tracking_id).execute()
        return True
    except Exception:
        return False


def _detect_category(description: str, english: str = "") -> str | None:
    """Preview of the category that Auto-detect will pick (same order as on submit).

    English text is tried first, then the Tamil / Tanglish original.
    Returns None when nothing has been typed yet.
    """
    original = _text(description)
    if not original:
        return None
    if not english and detect_language(original) != "en":
        key = "mka_english_" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:16]
        english = _text(st.session_state.get(key))
    category = "Other"
    if english:
        category = classify_complaint(english)
    if category == "Other":
        category = classify_complaint(original)
    return category


# --------------------------------------------------------------------------
# Citizen pages
# --------------------------------------------------------------------------


_LATIN_RE = re.compile(r"[A-Za-z]")


def _junk_reason(text: str) -> str | None:
    """Reason a complaint looks like noise or a test, or None if it looks real.

    Catches: wrong-language speech recognition (e.g. Thai script), the same
    word repeated over and over ("Bu da Bu da ..."), and text that is too short.
    """
    # Tamil vowel signs are not "alpha" in Python, so Tamil characters are counted directly.
    letters = [ch for ch in text if ch.isalpha() or _TAMIL_RE.match(ch)]
    if len(letters) < 5:
        return "புகார் மிகவும் சிறியதாக உள்ளது. இன்னும் கொஞ்சம் விவரமாகச் சொல்லுங்கள். / The complaint is too short. Please add a few more details."
    known = sum(1 for ch in letters if _TAMIL_RE.match(ch) or _LATIN_RE.match(ch))
    if known < 0.7 * len(letters):
        return "புகார் தமிழ் அல்லது ஆங்கிலத்தில் இல்லை. மீண்டும் பேசவும் அல்லது டைப் செய்யவும். / The complaint is not in Tamil or English. Please speak again or type it."
    words = re.findall(r"\w+", text.lower())
    if len(words) >= 6 and len(set(words)) / len(words) < 0.35:
        return "ஒரே வார்த்தை மீண்டும் மீண்டும் வருகிறது. மீண்டும் தெளிவாகச் சொல்லுங்கள். / The same words repeat many times. Please say it again clearly."
    return None


def _looks_like_junk(text: str) -> bool:
    """True for text that is not a real complaint: wrong script, repeated words or too short."""
    cleaned = " ".join(_text(text).split())
    letters = [ch for ch in cleaned if ch.isalpha()]
    if not letters:
        return True
    # Only Tamil and English letters are expected (speech recognition sometimes
    # returns Thai or other scripts by mistake).
    known = sum(1 for ch in letters if ch.isascii() or "\u0B80" <= ch <= "\u0BFF")
    if known / len(letters) < 0.8:
        return True
    words = cleaned.casefold().split()
    if len(words) < 2 and len(cleaned) < 10:
        return True
    # "Bu da Bu da Bu da ..." style repetition.
    if len(words) >= 6 and len(set(words)) / len(words) < 0.35:
        return True
    return False


def _is_duplicate_submit(location_name: str, district: str, description: str) -> bool:
    """True if this same complaint was already sent a moment ago (double tap on Submit)."""
    fingerprint = hashlib.sha256(
        f"{' '.join(location_name.split())}|{district}|{' '.join(description.split())}".encode("utf-8")
    ).hexdigest()
    now = time.time()
    last = st.session_state.get("mka_last_submit")
    if last and last[0] == fingerprint and now - last[1] < 90:
        return True
    st.session_state["mka_last_submit"] = (fingerprint, now)
    return False


def render_submit() -> None:
    _inject(_BASE_CSS)
    st.markdown(
        """
        <div class="mka-page-header">
            <h1>📝 Submit a Complaint</h1>
            <div class="mka-page-sub">Type any village, town, or area name below to locate it on the map, or click directly on the map to pin a spot.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if st.session_state.pop("mka_clear_form", False):
        st.session_state["mka_description"] = ""
        st.session_state["mka_location_name"] = ""
        st.session_state["mka_district"] = DISTRICT_PLACEHOLDER
        st.session_state["mka_category"] = AUTO_CATEGORY
    st.session_state.setdefault("mka_description", "")
    st.session_state.setdefault("mka_location_name", "")

    current_district = _text(st.session_state.get("mka_district"))
    if current_district == DISTRICT_PLACEHOLDER:
        current_district = ""
    current_loc_text = ", ".join(
        part for part in (_text(st.session_state.get("mka_location_name")), current_district) if part
    )
    typed_lat, typed_lon = resolve_coordinates(current_loc_text) if current_loc_text else (None, None)

    selected_lat, selected_lon = None, None
    prev_click = st.session_state.get("mka_map_clicked")
    if isinstance(prev_click, tuple) and len(prev_click) == 2:
        selected_lat, selected_lon = prev_click

    if selected_lat is not None and selected_lon is not None:
        map_center = (selected_lat, selected_lon)
        map_zoom = 15
    elif typed_lat is not None and typed_lon is not None:
        map_center = (typed_lat, typed_lon)
        map_zoom = 14
    else:
        map_center = DEFAULT_MAP_CENTER
        map_zoom = 12

    if folium is not None and st_folium is not None:
        m = _new_map(map_center, map_zoom)
        m.add_child(folium.LatLngPopup())

        if typed_lat is not None and typed_lon is not None:
            folium.Marker(
                location=[typed_lat, typed_lon],
                tooltip=f"Located: {current_loc_text}",
                popup=f"<b>{_esc(current_loc_text)}</b><br>Lat: {typed_lat:.5f}, Lon: {typed_lon:.5f}",
                icon=folium.Icon(color="blue", icon="map-marker"),
            ).add_to(m)

        if selected_lat is not None and selected_lon is not None:
            folium.Marker(
                location=[selected_lat, selected_lon],
                tooltip="Pinned Spot",
                popup=f"Pinned Spot<br>Lat: {selected_lat:.5f}, Lon: {selected_lon:.5f}",
                icon=folium.Icon(color="red", icon="info-sign"),
            ).add_to(m)

        map_data = st_folium(m, height=340, use_container_width=True, key="submit_map")
        if map_data and map_data.get("last_clicked"):
            clicked_lat = _coord(map_data["last_clicked"].get("lat"), -90, 90)
            clicked_lon = _coord(map_data["last_clicked"].get("lng"), -180, 180)
            if clicked_lat is not None and clicked_lon is not None:
                if (clicked_lat, clicked_lon) != (selected_lat, selected_lon):
                    selected_lat, selected_lon = clicked_lat, clicked_lon
                    st.session_state["mka_map_clicked"] = (clicked_lat, clicked_lon)
                    st.rerun()

        if selected_lat is not None and selected_lon is not None:
            st.markdown(
                f'<div class="mka-loc-banner">📍 <span class="mka-loc-coords">Pinned Coordinates: Lat {selected_lat:.5f}, Lon {selected_lon:.5f}</span></div>',
                unsafe_allow_html=True,
            )
        elif typed_lat is not None and typed_lon is not None:
            st.markdown(
                f'<div class="mka-loc-banner">📍 Located \'<span class="mka-loc-place">{_esc(current_loc_text)}</span>\': <span class="mka-loc-coords">Lat {typed_lat:.5f}, Lon {typed_lon:.5f}</span></div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="mka-loc-banner info">🗺️ <span class="mka-loc-coords">Click anywhere on the map to pin coordinates, or enter a Village / Area Name below.</span></div>',
                unsafe_allow_html=True,
            )

    # The dropdown text itself shows the detected category, e.g. "Auto-detect (recommended) → Garbage".
    detected_now = _detect_category(st.session_state.get("mka_description", ""))

    def _category_label(option: str) -> str:
        if option == AUTO_CATEGORY and detected_now:
            return f"{AUTO_CATEGORY} → {detected_now}"
        return option

    category = st.selectbox(
        "Category",
        [AUTO_CATEGORY] + COMPLAINT_CATEGORIES,
        key="mka_category",
        format_func=_category_label,
    )

    # Mandatory fields: custom labels so the red star stays red in dark and light mode.
    dist_col, area_col = st.columns([2, 3])
    with dist_col:
        st.markdown(
            '<p class="mka-req-label">District <span class="mka-req">*</span></p>',
            unsafe_allow_html=True,
        )
        district = st.selectbox(
            "District",
            [DISTRICT_PLACEHOLDER] + TN_DISTRICTS,
            key="mka_district",
            label_visibility="collapsed",
        )
    with area_col:
        st.markdown(
            '<p class="mka-req-label">Village / Area / Street <span class="mka-req">*</span></p>',
            unsafe_allow_html=True,
        )
        location_name = st.text_input(
            "Village / Area / Street",
            placeholder="e.g., Velachery, Murugan Street, Avadi",
            key="mka_location_name",
            label_visibility="collapsed",
        )

    # Complaints are anonymous: no name, phone number or login is ever asked for.
    st.markdown(
        '<div class="mka-loc-banner info">🔒 <span class="mka-loc-coords">'
        "உங்கள் பெயர், மொபைல் எண் எதுவும் கேட்கப்படாது. யார் புகார் கொடுத்தார்கள் என்பது யாருக்கும் தெரியாது. "
        "/ Your complaint is anonymous. Please do not write your name or phone number in the complaint."
        "</span></div>",
        unsafe_allow_html=True,
    )

    # The voice block must still run before the description text area is created.
    _render_voice_input()

    description = st.text_area(
        "Complaint Details",
        height=150,
        key="mka_description",
        help="Type your complaint, or use the microphone above and edit the recognised text here. "
        "Press Ctrl+Enter or click outside the box to see the detected category.",
    )
    st.caption("எழுதி முடித்ததும் பெட்டிக்கு வெளியே தொடவும் — Category தானாக மாறும். / Tap outside the box when done; the category updates.")
    english_version = render_english_review(description, _translate_to_english)

    # Live preview of the category (updates as soon as the complaint text is entered).
    if category == AUTO_CATEGORY:
        preview = _detect_category(description, english_version)
        if preview:
            st.markdown(
                f'<div class="mka-loc-banner">🔍 Detected category: '
                f'<span class="mka-loc-place">{_esc(preview)}</span></div>',
                unsafe_allow_html=True,
            )

    if st.button("Submit Complaint", type="primary", use_container_width=True, key="mka_submit_button"):
        if district == DISTRICT_PLACEHOLDER:
            st.error("Please select your district.")
        elif not location_name.strip():
            st.error("Village / Area Name is required. Please enter your village, town or area.")
        elif not description.strip():
            st.error("Please provide complaint details using voice or text.")
        elif _looks_like_junk(description):
            st.error(
                "புகார் தெளிவாக இல்லை. தயவுசெய்து மீண்டும் தெளிவாகச் சொல்லுங்கள் அல்லது எழுதுங்கள். / "
                "The complaint is not clear. Please speak or type it again in Tamil or English."
            )
        elif _junk_reason(description):
            st.error(_junk_reason(description))
        elif _is_duplicate_submit(location_name, district, description):
            st.info("இந்தப் புகார் ஏற்கனவே பதிவு செய்யப்பட்டுள்ளது. / This complaint was already submitted.")
        else:
            # Saved as "Area, District" in the existing location column (no database change needed).
            clean_loc = f"{' '.join(location_name.split())}, {district}"
            final_lat, final_lon = selected_lat, selected_lon
            if (final_lat is None or final_lon is None) and clean_loc:
                auto_lat, auto_lon = resolve_coordinates(clean_loc)
                if auto_lat is not None and auto_lon is not None:
                    final_lat, final_lon = auto_lat, auto_lon

            saved_text, original_for_db, language = prepare_for_saving(description, english_version)

            final_category = category
            if category == AUTO_CATEGORY:
                # Classify the English text first, then the Tamil / Tanglish original if that finds nothing.
                final_category = classify_complaint(saved_text)
                if final_category == "Other" and original_for_db:
                    final_category = classify_complaint(original_for_db)

            trk_id = f"MKAI-{secrets.randbelow(900000) + 100000}"
            for _ in range(5):
                try:
                    if not get_complaint_by_tracking_id(trk_id):
                        break
                except Exception:
                    break
                trk_id = f"MKAI-{secrets.randbelow(900000) + 100000}"
            payload = {
                "tracking_id": trk_id,
                "category": final_category,
                "description": saved_text,
                "location": clean_loc,
                "latitude": final_lat,
                "longitude": final_lon,
                "status": "Submitted",
            }
            if save_complaint(payload):
                # Only the English text is stored; the Tamil / Tanglish original is not saved separately.
                st.session_state.pop("mka_submit_warning", None)
                coord_msg = (
                    f" · Coordinates: {final_lat:.4f}, {final_lon:.4f}"
                    if final_lat is not None and final_lon is not None
                    else ""
                )
                st.session_state["mka_submit_flash"] = (
                    f"Complaint registered successfully! Tracking ID: **{trk_id}**{coord_msg}"
                )
                st.session_state["mka_last_tracking_id"] = trk_id
                st.session_state["mka_clear_form"] = True
                st.session_state.pop("mka_map_clicked", None)
                st.rerun()
            else:
                st.session_state.pop("mka_last_submit", None)

    # The confirmation stays right below the Submit button until the user closes it,
    # so the Tracking ID can be noted down (the code box has a copy button).
    flash = st.session_state.get("mka_submit_flash")
    if flash:
        st.success(flash)
        last_id = st.session_state.get("mka_last_tracking_id")
        if last_id:
            st.markdown(
                '<div class="mka-id-box">'
                "<small>உங்கள் Tracking ID / Your Tracking ID</small>"
                f"<b>{_esc(last_id)}</b>"
                "<small>இதை ஒரு காகிதத்தில் எழுதி வைத்துக்கொள்ளுங்கள் அல்லது ஸ்கிரீன்ஷாட் எடுங்கள். "
                "இந்த எண் இல்லாமல் புகாரைப் பார்க்க முடியாது.<br>"
                "Write this down or take a screenshot. You need it to check your complaint.</small>"
                "</div>",
                unsafe_allow_html=True,
            )
            st.code(last_id, language=None)
            st.download_button(
                "⬇️ Save receipt / ரசீதைச் சேமிக்க",
                data=(
                    "Makkal Kural AI - Complaint Receipt\n"
                    f"Tracking ID: {last_id}\n"
                    f"Date: {datetime.now(IST).strftime('%d %b %Y, %H:%M')}\n\n"
                    "Check status on the Track page using this Tracking ID.\n"
                    "இந்த Tracking ID-ஐ வைத்து Track பக்கத்தில் நிலையைப் பார்க்கலாம்.\n"
                ),
                file_name=f"{last_id}.txt",
                mime="text/plain",
                key="mka_receipt_download",
            )
        flash_warning = st.session_state.get("mka_submit_warning")
        if flash_warning:
            st.warning(flash_warning)
        if st.button("✔ Got it, close", key="mka_submit_flash_close"):
            for flash_key in ("mka_submit_flash", "mka_last_tracking_id", "mka_submit_warning"):
                st.session_state.pop(flash_key, None)
            st.rerun()


def _timeline_html(record: dict) -> str:
    """Submitted -> In Progress -> Resolved, like a delivery tracker."""
    bucket = record["_bucket"]
    reached = {"Resolved": 3, "In Progress": 2}.get(bucket, 1)
    updated = _parse_dt(record.get("updated_at"))
    steps = [
        ("📝", "Submitted", _date_label(record)),
        ("🛠️", "In Progress", ""),
        ("✅", "Resolved", ""),
    ]
    if updated is not None and reached > 1:
        icon, label, _ = steps[reached - 1]
        steps[reached - 1] = (icon, label, updated.strftime("%d %b %Y"))
    parts = ['<div class="mka-timeline">']
    for i, (icon, label, when) in enumerate(steps, start=1):
        state = "done" if i < reached else "current" if i == reached else "todo"
        if i > 1:
            parts.append(f'<div class="mka-tl-line {"done" if i <= reached else ""}"></div>')
        when_html = f"<small>{_esc(when)}</small>" if when and when != "—" else "<small>&nbsp;</small>"
        parts.append(
            f'<div class="mka-tl-step {state}"><div class="mka-tl-dot">{icon}</div>'
            f"<b>{_esc(label)}</b>{when_html}</div>"
        )
    parts.append("</div>")
    return "".join(parts)


def _track_card_html(r: dict, show_description: bool) -> str:
    notes_html = (
        f'<div class="mka-track-notes"><b>Resolution Notes:</b> {_esc(r["_resolution_notes"])}</div>'
        if r["_resolution_notes"]
        else ""
    )
    description_html = (
        f'<div class="mka-track-row"><b>Description:</b> {_esc(r["_description"]) or "—"}</div>'
        if show_description
        else ""
    )
    # One string with no line breaks: an empty part used to leave a blank line,
    # which ends the HTML block in Markdown and shows the rest as code.
    return (
        '<div class="mka-track-card">'
        '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px;">'
        f'<span style="font-size:18px;font-weight:800;color:#ffffff;">🎫 {_esc(r["_tracking_id"])}</span>'
        f"{_pill(r)}</div>"
        f"{_timeline_html(r)}"
        f'<div class="mka-track-row"><b>Category:</b> {_esc(r["_category"])}</div>'
        f'<div class="mka-track-row"><b>Location:</b> {_esc(r["_location"])}</div>'
        f"{description_html}"
        f'<div class="mka-track-row"><b>Reported On:</b> {_esc(_date_label(r, True))}</div>'
        f"{notes_html}"
        "</div>"
    )


def render_tracking() -> None:
    _inject(_BASE_CSS)
    st.markdown(
        '<div class="mka-page-header">'
        "<h1>🔎 Track Complaint Status</h1>"
        '<div class="mka-page-sub">உங்கள் Tracking ID-ஐ உள்ளிடுங்கள் (உதாரணம்: MKAI-123456) / '
        "Enter your Tracking ID to check your complaint.</div>"
        "</div>",
        unsafe_allow_html=True,
    )
    tracking_id = st.text_input(
        "Tracking ID", placeholder="e.g., MKAI-855485", key="mka_track_input"
    ).strip().upper()
    if tracking_id:
        if tracking_id.isdigit():
            tracking_id = f"MKAI-{tracking_id}"  # typing just the number also works
        records = get_complaint_by_tracking_id(tracking_id)
        if records:
            for item in records:
                # The complaint text is never shown here: Tracking IDs are short and
                # could be guessed, and the person who filed it already knows what it says.
                st.markdown(_track_card_html(normalise_record(item), show_description=False), unsafe_allow_html=True)
        else:
            st.warning("இந்த Tracking ID-க்கு புகார் எதுவும் இல்லை. எண்ணைச் சரிபார்க்கவும். / No complaint found for this Tracking ID.")


# --------------------------------------------------------------------------
# All Complaints page
# --------------------------------------------------------------------------


def _public_table_html(records: list[dict]) -> str:
    head = "<tr><th>ID</th><th>Category</th><th>Location</th><th>Status</th></tr>"
    body = []
    for r in records[:PUBLIC_TABLE_ROWS]:
        extra = ""
        if PUBLIC_SHOW_DESCRIPTION and r["_description"]:
            extra = f'<small>{_esc(_shorten(r["_description"], 70))}</small>'
        body.append(
            f'<tr><td class="id">{_esc(r["_tracking_id"])}<small>{_esc(_date_label(r))}</small></td>'
            f'<td>{_esc(r["_category"])}{extra}</td><td>{_esc(r["_location"])}</td><td>{_pill(r)}</td></tr>'
        )
    return f'<div class="mka-tablewrap"><table class="mka-table"><thead>{head}</thead><tbody>{"".join(body)}</tbody></table></div>'


def _status_matches(record: dict, choice: str) -> bool:
    """Status filter. "Submitted" is a sub-group of Pending, so it is matched on the
    exact status text; "Pending" covers everything still awaiting action."""
    if choice == "All":
        return True
    if choice == "Submitted":
        return record["_status"].strip().lower() == "submitted"
    return record["_bucket"] == choice


def render_public() -> None:
    _inject(_BASE_CSS)
    st.markdown(_panel_title("📋", "Public Complaints & Interactive Map"), unsafe_allow_html=True)

    records = _load_records()
    if records is None:
        return
    if not records:
        st.info("No complaints have been submitted yet.")
        return

    f1, f2, f3 = st.columns([3, 2, 2])
    search = f1.text_input("Search", placeholder="Search by ID, category or area", key="pub_search")
    status_choice = f2.selectbox("Status", ["All", "Submitted", "Pending", "In Progress", "Resolved"], key="pub_status")
    categories = ["All"] + [label for label, _ in _group_counts([r["_category"] for r in records])]
    category_choice = f3.selectbox("Category", categories, key="pub_category")

    needle = search.strip().casefold()
    filtered = [
        r
        for r in records
        if _matches(r, needle, PUBLIC_SHOW_DESCRIPTION)
        and _status_matches(r, status_choice)
        and (category_choice == "All" or r["_category"].casefold() == category_choice.casefold())
    ]

    left, right = st.columns([5, 7])
    with left:
        st.markdown(
            '<div class="mka-card-head" style="color:#fff">Recent Complaints Table</div>',
            unsafe_allow_html=True,
        )
        if filtered:
            st.markdown(_public_table_html(filtered), unsafe_allow_html=True)
            if len(filtered) > PUBLIC_TABLE_ROWS:
                st.caption(f"Showing the latest {PUBLIC_TABLE_ROWS} of {len(filtered)} matching complaints. Use search to narrow the list.")
            else:
                st.caption(f"{len(filtered)} complaint(s).")
        else:
            st.info("No complaints match your search or filters.")
    with right:
        _map_section(filtered, 520, "public_map", PUBLIC_SHOW_DESCRIPTION)


# --------------------------------------------------------------------------
# Admin login & dashboard
# --------------------------------------------------------------------------


def _init_admin_state() -> None:
    st.session_state.setdefault("mka_failed_attempts", 0)
    st.session_state.setdefault("mka_lockout_until", 0.0)
    st.session_state.setdefault("mka_admin_authenticated", False)
    st.session_state.setdefault("mka_show_admin_noti", False)


def _keys_match(supplied: str, expected: str) -> bool:
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


@st.cache_resource(show_spinner=False)
def _attempt_store() -> dict:
    """Server-side memory of failed admin attempts, so refreshing the page does not reset them."""
    return {"lock": threading.Lock(), "data": {}}


def _client_key() -> str:
    """Visitor address (Render passes it in X-Forwarded-For); 'unknown' if not available."""
    try:
        forwarded = st.context.headers.get("X-Forwarded-For", "")
        first = forwarded.split(",")[0].strip()
        return first or "unknown"
    except Exception:
        return "unknown"


def _load_attempts() -> None:
    store = _attempt_store()
    with store["lock"]:
        record = store["data"].get(_client_key(), {"failed": 0, "until": 0.0})
    st.session_state["mka_failed_attempts"] = record["failed"]
    st.session_state["mka_lockout_until"] = record["until"]


def _save_attempts() -> None:
    store = _attempt_store()
    with store["lock"]:
        store["data"][_client_key()] = {
            "failed": st.session_state["mka_failed_attempts"],
            "until": st.session_state["mka_lockout_until"],
        }


def _render_admin_login() -> None:
    _inject(_BASE_CSS, _LOGIN_CSS)
    _load_attempts()
    now = time.time()

    if st.session_state["mka_lockout_until"] and now >= st.session_state["mka_lockout_until"]:
        st.session_state["mka_lockout_until"] = 0.0
        st.session_state["mka_failed_attempts"] = 0
        _save_attempts()

    locked = now < st.session_state["mka_lockout_until"]
    remaining = int(math.ceil(st.session_state["mka_lockout_until"] - now)) if locked else 0

    expected = get_setting("ADMIN_ACCESS_KEY")
    configured = len(expected) == 6 and expected.isdigit()
    disabled = locked or not configured

    badge = "Locked" if locked else "Not configured" if not configured else "Awaiting Key"
    st.markdown(
        _panel_title("🔒", "Admin Verification", badge, "locked" if disabled else ""),
        unsafe_allow_html=True,
    )

    with st.container(key="mka_login_scene"):
        component_key = f"mka_admin_otp_component_{st.session_state['mka_failed_attempts']}"
        result = otp_input(disabled=disabled, key=component_key)

    if not configured:
        st.error(
            "Admin access is not configured. "
            "Set ADMIN_ACCESS_KEY to a six-digit number "
            "in Render environment variables or "
            "Streamlit secrets."
        )
        return

    if locked:
        st.error(f"Too many incorrect attempts. Try again in {remaining} seconds.")
        return

    if not isinstance(result, dict) or not result.get("submitted"):
        return

    code = str(result.get("code", "")).strip()
    if len(code) != 6 or not code.isdigit():
        st.warning("Please enter all 6 digits of the access key.")
    elif _keys_match(code, expected):
        st.session_state["mka_admin_authenticated"] = True
        st.session_state["mka_failed_attempts"] = 0
        st.session_state["mka_lockout_until"] = 0.0
        _save_attempts()
        st.rerun()
    else:
        st.session_state["mka_failed_attempts"] += 1
        attempts = st.session_state["mka_failed_attempts"]
        if attempts >= MAX_FAILED_ATTEMPTS:
            st.session_state["mka_lockout_until"] = time.time() + LOCKOUT_SECONDS
            _save_attempts()
            st.error(f"Maximum attempts exceeded. Locked for {LOCKOUT_SECONDS} seconds.")
        else:
            _save_attempts()
            st.error(f"Incorrect access key. ({attempts}/{MAX_FAILED_ATTEMPTS} failed attempts)")


def _render_admin_notifications(records: list[dict], bell_slot) -> None:
    """Single Notifications button; clicking it expands/collapses all notifications."""
    pending_rows = [r for r in records if r["_bucket"] == "Pending"]
    progress_rows = [r for r in records if r["_bucket"] == "In Progress"]
    resolved_rows = [r for r in records if r["_bucket"] == "Resolved"]
    missing_coords = [
        r for r in records
        if r["_bucket"] != "Resolved" and (r.get("_latitude") is None or r.get("_longitude") is None)
    ]

    total_alerts = len(pending_rows) + len(progress_rows) + len(missing_coords)
    btn_label = f"🔔 {total_alerts}"

    with bell_slot:
        if st.button(btn_label, use_container_width=True, key="mka_admin_noti_btn", help="Notifications"):
            st.session_state["mka_show_admin_noti"] = not st.session_state.get("mka_show_admin_noti", False)

    if not st.session_state.get("mka_show_admin_noti", False):
        return

    if not records:
        st.info("No complaints in the system yet.")
        return

    summary_lines = [
        f"<div style='font-size:14px;margin:4px 0;color:#fff;'>🆕 <b>{len(pending_rows)} Pending / New</b> complaint(s) awaiting action.</div>",
        f"<div style='font-size:14px;margin:4px 0;color:#fff;'>⏳ <b>{len(progress_rows)} In Progress</b> complaint(s) currently active.</div>",
        f"<div style='font-size:14px;margin:4px 0;color:#fff;'>✅ <b>{len(resolved_rows)} Resolved</b> complaint(s) completed.</div>",
    ]
    if missing_coords:
        summary_lines.append(
            f"<div style='font-size:14px;margin:4px 0;color:#fde68a;'>📍 <b>{len(missing_coords)} Active</b> complaint(s) have no map coordinates yet.</div>"
        )

    all_items = "".join(
        f"<div style='font-size:13px;line-height:1.5;margin:6px 0;padding:6px 8px;border-radius:8px;background:#1e293b;color:#f8fafc;'>"
        f"• <b>{_esc(r['_tracking_id'])}</b> — {_esc(r['_category'])} "
        f"({_esc(r['_location'])}) · {_pill(r)} · <span style='color:#cbd5e1;'>{_esc(_date_label(r, True))}</span></div>"
        for r in records
    )

    st.markdown(
        '<div class="mka-card mka-noti-panel">'
        '<div class="mka-card-head" style="margin-bottom:8px;">'
        "<span>🔔 All Admin Notifications</span>"
        f"<small>{len(records)} Total</small>"
        "</div>"
        f'{"".join(summary_lines)}'
        '<div style="font-size:12px;font-weight:700;color:#94a3b8;margin:12px 0 6px;">ALL COMPLAINT UPDATES</div>'
        f'<div style="max-height:280px;overflow-y:auto;">{all_items}</div>'
        "</div>",
        unsafe_allow_html=True,
    )


def _admin_table_html(records: list[dict]) -> str:
    head = "<tr><th>ID</th><th>Category</th><th>Description</th><th>Location</th><th>Status</th><th>Reported</th></tr>"
    body = []
    for r in records:
        description = r["_description"]
        body.append(
            f'<tr><td class="id">{_esc(r["_tracking_id"])}</td><td>{_esc(r["_category"])}</td>'
            f'<td title="{_esc(" ".join(description.split()))}">{_esc(_shorten(description, 80)) or "—"}</td>'
            f'<td>{_esc(r["_location"])}</td><td>{_pill(r)}</td><td class="muted">{_esc(_date_label(r, True))}</td></tr>'
        )
    return f'<div class="mka-tablewrap"><table class="mka-table"><thead>{head}</thead><tbody>{"".join(body)}</tbody></table></div>'


def _render_update_form(selected: dict) -> None:
    tid = selected["_tracking_id"]
    coords = (
        f'{selected["_latitude"]:.5f}, {selected["_longitude"]:.5f}'
        if selected["_latitude"] is not None and selected["_longitude"] is not None
        else "not saved"
    )
    st.markdown(
        '<div class="mka-card">'
        f'<div class="mka-card-head"><span>{_esc(tid)} · {_esc(selected["_category"])}</span>{_pill(selected)}</div>'
        f'<div style="font-size:13px;color:#cbd5e1"><b>Location:</b> {_esc(selected["_location"])} '
        f"&nbsp;·&nbsp; <b>Coordinates:</b> {_esc(coords)} &nbsp;·&nbsp; <b>Reported:</b> {_esc(_date_label(selected, True))}</div>"
        f'<div style="font-size:14px;margin-top:8px;color:#f8fafc">{_esc(selected["_description"]) or "No description provided."}</div>'
        + (
            f'<div style="font-size:13px;margin-top:6px;color:#cbd5e1"><b>Original (Tamil / Tanglish):</b> {_esc(selected["_description_original"])}</div>'
            if selected.get("_description_original")
            else ""
        )
        + "</div>",
        unsafe_allow_html=True,
    )

    options = list(STATUSES)
    if selected["_status"] not in options:
        options.append(selected["_status"])
    with st.form(f"mka_update_{tid}"):
        new_status = st.selectbox("New status", options, index=options.index(selected["_status"]))
        notes = st.text_area("Resolution notes", value=selected["_resolution_notes"])
        if st.form_submit_button("Save update", type="primary"):
            if update_status(tid, new_status, notes):
                st.success("Status updated.")
                st.rerun()


def _delete_complaints(tracking_ids: list[str]) -> tuple[int, str | None]:
    """Permanently delete complaints. Only called from the logged-in Admin page."""
    try:
        client = _database.get_supabase_client()
        if client is None:
            return 0, "Database is not connected."
        table = getattr(_database, "TABLE_NAME", "complaints")
        client.table(table).delete().in_("tracking_id", tracking_ids).execute()
        try:
            st.cache_data.clear()
        except Exception:
            pass
        return len(tracking_ids), None
    except Exception as exc:
        return 0, f"Delete failed ({type(exc).__name__})."


def _render_delete_section(records: list[dict]) -> None:
    """Admin-only dustbin: nothing is ever deleted automatically."""
    st.markdown('<div class="mka-section">🗑️ Dustbin (Delete Complaints)</div>', unsafe_allow_html=True)
    with st.expander("Open dustbin: choose complaints to delete permanently"):
        st.caption(
            "Complaints are never deleted automatically. Only you can delete them here, "
            "and a deleted complaint cannot be recovered."
        )
        mode = st.radio(
            "Show",
            ["All complaints", "Resolved only"],
            horizontal=True,
            key="mka_trash_filter",
        )
        pool = [r for r in records if mode == "All complaints" or r["_bucket"] == "Resolved"]
        labels = {
            f"{r['_tracking_id']} · {r['_category']} · {r['_location']} ({r['_status']})": r["_tracking_id"]
            for r in pool
        }
        if not labels:
            st.info("Nothing to show here.")
            return
        version = st.session_state.get("mka_trash_version", 0)
        chosen = st.multiselect(
            "Select complaints to delete", list(labels.keys()), key=f"mka_trash_select_{version}"
        )
        confirm = st.checkbox(
            "I understand this deletes the selected complaints permanently.",
            key=f"mka_trash_confirm_{version}",
        )
        if st.button(
            f"🗑️ Delete selected ({len(chosen)})",
            type="primary",
            disabled=not (chosen and confirm),
            key="mka_trash_button",
        ):
            deleted, error = _delete_complaints([labels[c] for c in chosen])
            if error:
                st.error(error)
            else:
                st.session_state["mka_trash_version"] = version + 1
                st.success(f"{deleted} complaint(s) deleted.")
                st.rerun()


def render_admin() -> None:
    _init_admin_state()
    if not st.session_state["mka_admin_authenticated"]:
        _render_admin_login()
        return

    _inject(_BASE_CSS)
    top_l, top_bell, top_r = st.columns([6, 0.8, 1])
    with top_l:
        st.markdown(_panel_title("🛡️", "Admin Dashboard"), unsafe_allow_html=True)
    with top_r:
        if st.button("Log out", use_container_width=True, key="mka_admin_logout"):
            st.session_state["mka_admin_authenticated"] = False
            st.session_state["mka_show_admin_noti"] = False
            st.rerun()

    records = _load_records()
    if records is None:
        return

    _render_admin_notifications(records, top_bell)

    total = len(records)
    pending = sum(1 for r in records if r["_bucket"] == "Pending")
    in_progress = sum(1 for r in records if r["_bucket"] == "In Progress")
    resolved = sum(1 for r in records if r["_bucket"] == "Resolved")
    pct = int(round((resolved / total) * 100)) if total > 0 else 0

    cat_items = _group_counts([r["_category"] for r in records])
    category_count = len(cat_items)
    if len(cat_items) > CHART_MAX_BARS:
        rest = cat_items[CHART_MAX_BARS - 1 :]
        cat_items = cat_items[: CHART_MAX_BARS - 1] + [(f"+{len(rest)} more", sum(n for _, n in rest))]
    trend_pts, undated_count = _trend_points(records, days=7)
    undated_note = (
        f"<div class='mka-note'>{undated_count} record(s) have no timestamp and are excluded from the daily trend.</div>"
        if undated_count
        else ""
    )

    # Built as one string with no line breaks. The old indented triple-quoted
    # version left a blank line when undated_note was empty; Markdown ends the
    # HTML block there and showed the closing </div> tags as a code block.
    sheet_html = "".join(
        [
            '<div class="mka-sheet">',
            _kpi_html(total, pending, in_progress, resolved, pct),
            '<div class="mka-grid2">',
            '<div class="mka-card">',
            f'<div class="mka-card-head">Complaints by Category <small>{category_count} categories</small></div>',
            _bar_chart_svg(cat_items),
            "</div>",
            '<div class="mka-card">',
            '<div class="mka-card-head">Reports Received (7 Days) <small>IST</small></div>',
            _line_chart_svg(trend_pts),
            undated_note,
            "</div>",
            "</div>",
            "</div>",
        ]
    )
    st.markdown(sheet_html, unsafe_allow_html=True)

    st.markdown('<div class="mka-section">📋 All Registered Complaints</div>', unsafe_allow_html=True)
    if records:
        st.markdown(_admin_table_html(records), unsafe_allow_html=True)
        st.markdown('<div class="mka-section">✏️ Update Complaint Status</div>', unsafe_allow_html=True)
        options_map = {
            f"{r['_tracking_id']} · {r['_category']} · {r['_location']} ({r['_status']})": r
            for r in records
        }
        chosen_label = st.selectbox("Select a complaint", list(options_map.keys()), key="mka_admin_select")
        _render_update_form(options_map[chosen_label])
    else:
        st.info("No complaints found.")

    if records:
        _render_delete_section(records)

    st.markdown('<div class="mka-section">🗺️ Complaint Map</div>', unsafe_allow_html=True)
    _map_section(records, 450, "admin_map", True)
