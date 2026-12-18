from __future__ import annotations

import asyncio
import heapq
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .aw_client import ActivityWatchClient
from .collector import ActivityCollector

SHANGHAI = timezone(timedelta(hours=8))
WINDOW = "aw-watcher-window_"
AFK = "aw-watcher-afk_"


def stamp(t):
    return (
        t.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def interval(event):
    start = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return start, start + timedelta(seconds=float(event["duration"]))


@dataclass
class Device:
    name: str
    priority: int
    collector: ActivityCollector
    alias: str = ""
    mode: str = "active"
    last_online: str | None = None
    synced_at: str | None = None
    status: str = "OFFLINE"
    cursor: datetime | None = None
    last: datetime | None = None
    active_since: datetime | None = None
    data: dict = field(default_factory=dict)
    error: str | None = None

    @property
    def label(self):
        return self.alias or self.name

    def settings(self):
        return {
            "name": self.name,
            "alias": self.alias,
            "priority": self.priority,
            "mode": self.mode,
            "url": self.collector.aw.base_url,
            "last_online": self.last_online,
            "synced_at": self.synced_at,
        }

    async def _fetch(self, now, timeout, lookback):
        if not self.collector.buckets:
            await self.collector.discover_buckets()
        if not all(self.collector.buckets.get(k) for k in ("window", "afk")):
            self.collector.buckets.clear()
            raise ValueError("missing window or AFK")
        start = max(
            self.cursor or now - timedelta(minutes=lookback), now - timedelta(hours=1)
        )
        # AW can extend the last heartbeat without creating a new event.
        return await self.collector.collect(
            start,
            now,
            window_start=min(start, now - timedelta(seconds=timeout))
            if self.cursor
            else now - timedelta(hours=1),
        )

    async def poll(self, now, timeout, lookback):
        try:
            self.data = await asyncio.wait_for(
                self._fetch(now, timeout, lookback), timeout=12
            )
            self.cursor = now
            self.last_online = stamp(now)
            self.error = None
            window, afk = self.data["window"], self.data["afk"]
            self.last = max((interval(e)[1] for e in window), default=None)
            fresh = now - timedelta(seconds=timeout)
            if not afk or interval(afk[-1])[1] < fresh:
                self.status = (
                    "UNKNOWN" if self.last and self.last >= fresh else "OFFLINE"
                )
            else:
                status = afk[-1]["data"]["status"]
                if status == "afk":
                    self.status = "AFK"
                elif not self.last or self.last < fresh:
                    self.status = "OFFLINE"
                else:
                    self.status = (
                        "ACTIVE" if status in ("not-afk", "active") else "UNKNOWN"
                    )
        except Exception as exc:
            self.error = type(exc).__name__
            self.collector.buckets.clear()
            self.data = {}
            if not self.last or (now - self.last).total_seconds() > timeout:
                self.status = "OFFLINE"
        # A watcher may have registered a new bucket after the initial discovery.
        if self.status in ("OFFLINE", "UNKNOWN"):
            self.collector.buckets.clear()
        if self.status != "ACTIVE":
            self.active_since = None
        elif not self.active_since:
            self.active_since = now


def choose(devices, current, now):
    active = [d for d in devices if d.status == "ACTIVE" and not d.error]
    best = max(active, key=lambda d: d.priority, default=None)
    if current and current.status == "ACTIVE":
        if (
            not best
            or best.priority <= current.priority
            or (now - best.active_since).total_seconds() < 30
        ):
            return current
    return best


def history_pairs(buckets, devices, device):
    # Keep the sync source as well as hostname so AFK never crosses machines.
    pairs = defaultdict(lambda: {"window": [], "afk": []})
    for key, meta in buckets.items():
        if meta.get("client") == "aw-watcher-enhanced" or key.startswith(
            "aw-watcher-enhanced_"
        ):
            continue
        if key.startswith(WINDOW) or meta.get("type") == "currentwindow":
            kind = "window"
        elif key.startswith(AFK) or meta.get("type") == "afkstatus":
            kind = "afk"
        else:
            continue
        base, _, source = key.partition("-synced-from-")
        host = meta.get("hostname") or base.removeprefix(WINDOW).removeprefix(AFK)
        pairs[(host.casefold(), source)][kind].append(key)
    for d in devices:
        if d.mode == "ignored":
            continue
        for (host, _), pair in sorted(pairs.items()):
            if (d.name and host != d.name.casefold()) or (
                device and host != device.casefold()
            ):
                continue
            if not pair["window"]:
                continue
            if len(pair["afk"]) != 1:
                raise RuntimeError("missing or ambiguous ActivityWatch pair")
            # SteamOS and desktop watchers can share one AFK timeline.
            # aggregate() already counts overlapping intervals only once.
            for window in sorted(pair["window"]):
                yield window, pair["afk"][0]


def credited_spans(intervals):
    """Intervals are ranked in gateway order, with smaller ranks winning ties."""
    starts, edges = defaultdict(list), set()
    for index, (rank, a, b, value) in enumerate(intervals):
        if a < b:
            starts[a].append((rank, b, index, value))
            edges.update((a, b))
    heap = []
    points = sorted(edges)
    for a, b in zip(points, points[1:]):
        for item in starts.get(a, ()):
            heapq.heappush(heap, item)
        while heap and heap[0][1] <= a:
            heapq.heappop(heap)
        if heap:
            yield a, b, heap[0][3]


def recent_summary(devices, detectors, now):
    cutoff = now - timedelta(hours=1)
    intervals = []
    for rank, device in enumerate(devices):
        detector = detectors.get(device.name.casefold())
        if device.mode != "active" or detector is None:
            continue
        # Keep previously observed time even when the device has since gone offline.
        away = sorted(detector.afk_intervals)
        for sample in detector.samples:
            if re.split(r"[/\\]", sample["app"])[-1].casefold() == "lockapp.exe":
                continue
            start, end = max(cutoff, sample["start"]), min(now, sample["end"])
            for left, right in away:
                if left >= end or start >= end:
                    break
                if right <= start:
                    continue
                if start < left:
                    intervals.append((rank, start, left, (rank, sample)))
                start = max(start, right)
            if start < end:
                intervals.append((rank, start, end, (rank, sample)))

    apps, seen, categories = {}, set(), defaultdict(float)
    for a, b, (rank, sample) in credited_spans(intervals):
        duration = (b - a).total_seconds()
        categories[sample["category"]] += duration
        row = apps.setdefault(sample["app"].casefold(), {"duration_seconds": 0, "event_count": 0})
        row["duration_seconds"] += duration
        source = sample["source_key"]
        if (rank, source) not in seen:
            seen.add((rank, source))
            row["event_count"] += 1
        row.update(app=sample["app"], title=sample["title"], category=sample["category"],
                   timestamp=stamp(a), event_id=source[-1] if source[0] == "id" else None)
    total = sum(categories.values())
    rows = sorted(apps.values(), key=lambda row: row["timestamp"], reverse=True)
    return rows, {name: seconds / total for name, seconds in categories.items()}


def aggregate(days, batches, categories):
    rules = []
    for c in sorted(categories, key=lambda c: -len(c["name"])):
        if c["rule"]["type"] != "regex":
            continue
        color = (c.get("data") or {}).get("color") or ""
        if not re.fullmatch(r"#[a-fA-F0-9]{3}(?:[a-fA-F0-9]{3})?", color):
            color = "#64748b"
        rules.append((re.compile(c["rule"]["regex"], re.I), c["name"][0], color))

    totals = {}
    daily = []
    for i, (begin, end) in enumerate(days):
        intervals = []
        for rank, rows in enumerate(batches):
            for event in rows[i]:
                app = event["data"].get("app") or ""
                if re.split(r"[/\\]", app)[-1].lower() == "lockapp.exe":
                    continue
                a, b = interval(event)
                a, b = max(a, begin), min(b, end)
                if b > a:
                    intervals.append((rank, a, b, app))
        seconds = 0
        for a, b, app in credited_spans(intervals):
            duration = (b - a).total_seconds()
            seconds += duration
            totals[app] = totals.get(app, 0) + duration
        daily.append({"date": begin.date().isoformat(), "seconds": seconds})

    total = sum(totals.values())
    groups = {}
    for app, duration in totals.items():
        name, color = next(
            ((n, c) for r, n, c in rules if r.search(app)), ("未分类", "#94a3b8")
        )
        group = groups.setdefault(
            name, {"name": name, "color": color, "seconds": 0, "apps": {}}
        )
        group["seconds"] += duration
        exe = re.split(r"[/\\]", app)[-1].strip()[:120] or "未知应用"
        group["apps"].setdefault(exe.lower(), {"name": exe, "seconds": 0})[
            "seconds"
        ] += duration
    for g in groups.values():
        g["percent"] = g["seconds"] * 100 / total
        g["apps"] = sorted(g["apps"].values(), key=lambda a: (-a["seconds"], a["name"]))
    return {
        "startDate": daily[0]["date"],
        "endDate": daily[-1]["date"],
        "timezone": "Asia/Shanghai",
        "totalSeconds": total,
        "daily": daily,
        "categories": sorted(groups.values(), key=lambda g: -g["seconds"]),
    }


def window_host(key, meta):
    if (
        key.startswith("aw-watcher-enhanced_")
        or meta.get("client") == "aw-watcher-enhanced"
    ):
        return None
    if key.startswith(WINDOW) or meta.get("type") == "currentwindow":
        return (
            meta.get("hostname") or key.removeprefix(WINDOW).split("-synced-from-")[0]
        )
    return None


def make_device(
    name, alias="", priority=10, mode="active", url="", last_online=None, synced_at=None
):
    if not isinstance(name, str) or not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}", name
    ):
        raise ValueError("无效的设备主机名")
    url = (url or f"http://{name}:5600").strip().rstrip("/")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.port == 0
    ):
        raise ValueError("无效的设备 API 地址")
    if (
        mode not in ("active", "paused", "ignored")
        or type(priority) is not int
        or not 0 <= priority <= 999
    ):
        raise ValueError("无效的设备状态或优先级")
    if not isinstance(alias, str) or len(alias) > 64 or not alias.isprintable():
        raise ValueError("无效的设备别名")
    return Device(
        name,
        priority,
        ActivityCollector(ActivityWatchClient(url), name),
        alias.strip(),
        mode,
        last_online,
        synced_at,
    )


class Gateway:
    def __init__(self, history, path: Path | None = None):
        self.history = history
        self.path = path
        self.devices = []
        self.primary = None
        self.lock = asyncio.Lock()
        self.cached_rules = {}
        self.center_online = False
        if path and path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("center") == history.base_url:
                self.devices = [make_device(**item) for item in state["devices"]]
                self.cached_rules = state.get("rules", {})

    def save(self):
        if not self.path:
            return
        state = {
            "center": self.history.base_url,
            "devices": [d.settings() for d in self.devices],
            "rules": self.cached_rules,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)

    def discover(self, buckets):
        known = {d.name.casefold(): d for d in self.devices}
        # Old and new sync buckets can coexist after hostname normalization.
        latest = {}
        for key, meta in buckets.items():
            name = window_host(key, meta)
            if not isinstance(name, str) or not name or not name.isascii():
                continue
            identity = name.casefold()
            end = (meta.get("metadata") or {}).get("end") or ""
            rank = (end, name == identity, name)
            if identity not in latest or rank > latest[identity]:
                latest[identity] = rank
        for identity, (_, _, name) in latest.items():
            device = known.get(identity)
            if device is None:
                try:
                    self.devices.append(make_device(name))
                except ValueError:
                    continue
            elif device.name != name:
                if device.collector.aw.base_url == f"http://{device.name}:5600":
                    device.collector.aw.base_url = f"http://{name}:5600"
                device.name = name
                device.collector.buckets.clear()
        self.devices.sort(key=lambda d: (-d.priority, d.name.casefold()))

    def edit(self, payload):
        identity = str(payload.get("name", "")).casefold()
        old = next((d for d in self.devices if d.name.casefold() == identity), None)
        if not old:
            raise ValueError("未知设备")
        new = make_device(
            **{
                **old.settings(),
                **{
                    k: payload[k]
                    for k in ("priority", "mode", "url", "alias")
                    if k in payload
                },
            }
        )
        if (
            new.mode == old.mode
            and new.collector.aw.base_url == old.collector.aw.base_url
        ):
            old.priority, old.alias = new.priority, new.alias
        else:
            self.devices[self.devices.index(old)] = new
            if self.primary is old:
                self.primary = None
        self.discover({})
        self.save()

    async def scan(self, now, timeout, lookback=10):
        await asyncio.gather(
            *(
                d.poll(now, timeout, lookback)
                for d in self.devices
                if d.mode == "active"
            )
        )
        self.primary = choose(
            [d for d in self.devices if d.mode == "active"], self.primary, now
        )
        self.save()
        return self.primary

    async def summary(self, count, end_date, device=""):
        now = datetime.now(SHANGHAI)
        end_day = datetime.combine(end_date, datetime.min.time(), SHANGHAI)
        days = []
        for offset in reversed(range(count)):
            start = end_day - timedelta(days=offset)
            days.append((start, min(now, start + timedelta(days=1))))
        async with self.lock:
            settings, buckets = await asyncio.gather(
                self.history.get_settings(), self.history.get_buckets()
            )
            self.discover(buckets)
            selected = (settings.get("active_set_ids") or [""])[0]
            categories = next(
                (
                    s["categories"]
                    for s in settings.get("category_sets", [])
                    if s["id"] == selected
                ),
                None,
            )
            if categories is None:
                categories = settings.get("classes")
            if not categories:
                raise RuntimeError("missing category rules")
            batches, last = [], None
            for key, afk in history_pairs(buckets, self.devices, device):
                rows = await self.history.active_windows(key, afk, days)
                if len(rows) != count:
                    raise RuntimeError("incomplete ActivityWatch result")
                batches.append(rows)
                latest = await self.history.latest(key)
                if latest:
                    at = interval(latest[0])[1]
                    last = max(last or at, at)
            if not batches:
                raise RuntimeError("no matching ActivityWatch buckets")
            result = await asyncio.to_thread(aggregate, days, batches, categories)
            return dict(
                result, updatedAt=stamp(now), lastActivity=stamp(last) if last else None
            )
