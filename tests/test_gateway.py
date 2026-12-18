import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from services.activity_gateway import (
    AFK,
    SHANGHAI,
    WINDOW,
    Gateway,
    aggregate,
    history_pairs,
    stamp,
)

NOW = datetime(2026, 12, 18, 12, tzinfo=SHANGHAI)
CONFIG = [
    {"name": "PC", "priority": 10, "url": "http://pc"},
    {"name": "Deck", "priority": 20, "url": "http://deck"},
]


def event(start, duration, **data):
    return {"timestamp": stamp(start), "duration": duration, "data": data}


class Source:
    def __init__(self, name):
        self.name = name
        self.base_url = "http://" + name.lower()
        self.status = "not-afk"

    async def get_buckets(self):
        return {
            prefix + host: {"hostname": host, "client": prefix[:-1]}
            for prefix in (WINDOW, AFK)
            for host in [self.name, "unrelated"]
        }

    async def get_events(self, bucket, start, end):
        if self.status == "error":
            raise ConnectionError()
        if bucket.startswith(AFK) and not self.status:
            return []
        return [
            event(end - timedelta(seconds=10), 10, app=self.name, status=self.status)
        ]


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.g = Gateway(Source("Center"))
        self.buckets = {
            prefix + item["name"]: {"hostname": item["name"]}
            for item in CONFIG
            for prefix in (WINDOW, AFK)
        }
        self.g.discover(self.buckets)
        for item in CONFIG:
            self.g.edit(item)
        self.deck, self.pc = self.g.devices
        for d in self.g.devices:
            d.collector.aw = Source(d.name)

    async def test_switch(self):
        self.deck.collector.aw.status = "afk"
        self.assertIs(await self.g.scan(NOW, 180), self.pc)
        self.assertEqual(len(self.pc.data["window"]), 1)
        self.deck.collector.aw.status = "not-afk"
        for seconds, expected in [(30, self.pc), (59, self.pc), (60, self.deck)]:
            self.assertIs(
                await self.g.scan(NOW + timedelta(seconds=seconds), 180), expected
            )
        self.deck.collector.aw.status = "afk"
        self.assertIs(await self.g.scan(NOW + timedelta(seconds=61), 180), self.pc)
        self.pc.collector.aw.status = "afk"
        self.assertIsNone(await self.g.scan(NOW + timedelta(seconds=62), 180))

    async def test_timeout(self):
        self.assertIs(await self.g.scan(NOW, 180), self.deck)
        self.deck.collector.aw.status = "error"
        self.assertIs(await self.g.scan(NOW + timedelta(seconds=30), 180), self.deck)
        self.assertIs(await self.g.scan(NOW + timedelta(seconds=181), 180), self.pc)

    def test_rediscover_case_change(self):
        g = Gateway(Source("Center"))
        g.discover({WINDOW + "PC": {"hostname": "PC"}})
        pc = g.devices[0]
        pc.collector.buckets["window"] = ["old"]
        g.primary = pc
        g.discover({WINDOW + "pc": {"hostname": "pc"}})
        self.assertEqual(g.devices, [pc])
        self.assertIs(g.primary, pc)
        self.assertEqual(pc.name, "pc")
        self.assertEqual(pc.collector.aw.base_url, "http://pc:5600")
        self.assertFalse(pc.collector.buckets)
        g.edit({"name": "PC", "alias": "电脑", "url": "http://custom:5600", "priority": 42})
        buckets = {
            WINDOW + "PC": {"hostname": "PC", "metadata": {"end": stamp(NOW)}},
            WINDOW + "pc": {"hostname": "pc", "metadata": {"end": stamp(NOW - timedelta(minutes=1))}},
        }
        for items in (buckets, dict(reversed(list(buckets.items())))):
            g.discover(items)
            pc, = g.devices
            self.assertEqual((pc.name, pc.alias, pc.priority), ("PC", "电脑", 42))
            self.assertEqual(pc.collector.aw.base_url, "http://custom:5600")

    async def test_new_watcher_after_discovery(self):
        source = self.deck.collector.aw
        buckets = await source.get_buckets()
        source.get_buckets = AsyncMock(return_value=buckets)
        original = source.get_events

        async def events(key, start, end):
            if key.startswith(WINDOW):
                return []
            return await original(key, start, end)

        source.get_events = events
        await self.deck.poll(NOW, 180, 10)
        self.assertEqual(self.deck.status, "OFFLINE")
        buckets["aw-watcher-steamos_Deck"] = {"hostname": "Deck", "type": "currentwindow"}
        await self.deck.poll(NOW + timedelta(seconds=30), 180, 10)
        self.assertEqual(self.deck.status, "ACTIVE")
        self.g.discover(buckets)
        self.assertEqual(
            set(history_pairs(buckets, self.g.devices, "Deck")),
            {(WINDOW + "Deck", AFK + "Deck"), ("aw-watcher-steamos_Deck", AFK + "Deck")},
        )

    async def test_missing_afk(self):
        self.deck.collector.aw.status = None
        self.assertIs(await self.g.scan(NOW, 180), self.pc)
        self.assertEqual(self.deck.status, "UNKNOWN")

    async def test_persist(self):
        with TemporaryDirectory() as temp:
            self.g.path = Path(temp) / "devices.json"
            await self.g.scan(NOW, 180)
            self.g.edit({"name": "Deck", "alias": "掌机", "priority": 23})
            restored = Gateway(self.g.history, self.g.path)
            restored.discover(self.buckets)
            self.assertEqual(len(restored.devices), 2)
            deck = restored.devices[0]
            self.assertEqual(
                (deck.label, deck.priority, deck.last_online), ("掌机", 23, stamp(NOW))
            )
            self.assertIsNone(deck.cursor)

    async def test_modes(self):
        self.g.edit({"name": "Deck", "mode": "paused"})
        self.assertIs(await self.g.scan(NOW, 180), self.pc)
        self.assertEqual(len(list(history_pairs(self.buckets, self.g.devices, ""))), 2)
        self.g.edit({"name": "Deck", "mode": "ignored"})
        self.g.discover(self.buckets)
        self.assertEqual(len(list(history_pairs(self.buckets, self.g.devices, ""))), 1)
        self.assertEqual(len(self.g.devices), 2)

    async def test_shared_priority(self):
        center = self.g.history
        center.get_buckets = AsyncMock(return_value=self.buckets)
        center.get_settings = AsyncMock(
            return_value={
                "active_set_ids": ["main"],
                "category_sets": [
                    {
                        "id": "main",
                        "categories": [
                            {
                                "rule": {"type": "regex", "regex": "Deck"},
                                "name": ["游戏"],
                            }
                        ],
                    }
                ],
            }
        )
        center.latest = AsyncMock(return_value=[])

        async def rows(key, afk, days):
            self.assertEqual(afk, key.replace(WINDOW, AFK))
            return [
                [event(start, 60, app=key.removeprefix(WINDOW))] for start, end in days
            ]

        center.active_windows = rows
        yesterday = datetime.now(SHANGHAI).date() - timedelta(days=1)
        self.assertIs(await self.g.scan(NOW, 180), self.deck)
        first = await self.g.summary(1, yesterday)
        self.assertEqual(first["totalSeconds"], 60)
        self.assertEqual(first["categories"][0]["name"], "游戏")
        self.g.edit({"name": "PC", "priority": 30})
        self.assertIs(await self.g.scan(NOW + timedelta(seconds=60), 180), self.pc)
        second = await self.g.summary(1, yesterday)
        self.assertEqual(second["categories"][0]["apps"][0]["name"], "PC")
        only = await self.g.summary(1, yesterday, "Deck")
        self.assertEqual(only["totalSeconds"], 60)
        self.assertEqual(only["categories"][0]["name"], "游戏")

    def test_overlap(self):
        low = [event(NOW, 7200, app="C:\\Code.exe", title="secret")]
        high = [
            event(NOW + timedelta(hours=1), 7200, app="Game"),
            event(NOW, 60, app="LockApp.exe"),
        ]
        rules = [{"name": ["游戏"], "rule": {"type": "regex", "regex": "game"}}]
        r = aggregate([(NOW, NOW + timedelta(hours=4))], [[high], [low]], rules)
        self.assertEqual(r["totalSeconds"], 10800)
        self.assertEqual([c["seconds"] for c in r["categories"]], [7200, 3600])
        self.assertEqual(r["categories"][0]["name"], "游戏")
        self.assertNotIn("secret", json.dumps(r))
        self.assertNotIn("C:", json.dumps(r))

    def test_history_pairing(self):
        buckets = {
            "aw-watcher-enhanced_PC-synced-from-PC": {
                "hostname": "PC",
                "type": "currentwindow",
            },
            "aw-watcher-window_PC-synced-from-PC": {"hostname": "PC"},
            "aw-watcher-afk_PC-synced-from-PC": {"hostname": "PC"},
            "steamos-game-synced-from-Deck": {
                "hostname": "Deck",
                "type": "currentwindow",
            },
            "steamos-input-synced-from-Deck": {"hostname": "Deck", "type": "afkstatus"},
        }
        pairs = list(history_pairs(buckets, self.g.devices, ""))
        self.assertEqual(
            pairs[0],
            ("steamos-game-synced-from-Deck", "steamos-input-synced-from-Deck"),
        )
        self.assertEqual(list(history_pairs(buckets, self.g.devices, "PC")), pairs[1:])
        del buckets["steamos-input-synced-from-Deck"]
        with self.assertRaises(RuntimeError):
            list(history_pairs(buckets, self.g.devices, ""))
