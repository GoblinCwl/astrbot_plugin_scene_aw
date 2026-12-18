import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from services.activity_gateway import Device, recent_summary
from services.parallel_scenes import ParallelScenes
from services.scene_detector import SceneDetector
from services.state_store import SemanticThread


class LiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.pc = Device("PC", 20, None)
        self.deck = Device("Deck", 10, None)
        self.devices = [self.pc, self.deck]
        self.detectors = {}
        for device in self.devices:
            device.status = "ACTIVE"
            device.active_since = self.now - timedelta(minutes=5)
            self.detectors[device.name.casefold()] = SceneDetector(hold_seconds=60)
        self.gateway = SimpleNamespace(primary=self.pc, devices=self.devices)

    def add(self, key, app, start, duration, away=False, bucket="one"):
        event = dict(id=1, _bucket=bucket, duration=duration,
                     timestamp=(self.now - timedelta(seconds=start)).isoformat(),
                     data=dict(app=app, title=app, status="afk"))
        self.detectors[key].add_events(
            window_events=[] if away else [event], afk_events=[event] if away else [],
            category_for_app=lambda name: name.lower(), now=self.now,
        )

    def summary(self):
        return recent_summary(self.devices, self.detectors, self.now)

    def test_shared_timeline(self):
        self.add("deck", "Game", 4000, 4100)
        self.add("pc", "Code", 300, 200)
        self.add("pc", "", 200, 50, away=True)
        self.pc.status = "OFFLINE"
        rows, profile = self.summary()
        self.assertEqual([r["duration_seconds"] for r in rows], [3450, 150])
        self.assertEqual([r["event_count"] for r in rows], [1, 1])
        self.assertEqual(profile, {"game": 3450/3600, "code": 150/3600})
        self.pc.mode = "ignored"
        self.assertEqual(self.summary()[1], {"game": 1})

    def test_bucket_ids_and_heartbeat(self):
        self.add("deck", "Game", 300, 60)
        self.add("deck", "Game", 300, 100)
        self.add("deck", "game", 200, 100, bucket="two")
        self.add("pc", "GAME", 100, 100)
        self.add("pc", "LockApp.exe", 500, 200, bucket="two")
        rows, profile = self.summary()
        self.assertEqual(profile, {"game": 1})
        self.assertEqual(rows[0]["event_count"], 3)
        self.assertEqual(rows[0]["duration_seconds"], 300)

    async def test_parallel(self):
        self.add("pc", "Code", 300, 300)
        self.add("deck", "Game", 300, 300)
        self.assertEqual(self.summary()[1], {"code": 1})
        scenes = ParallelScenes()
        model = SimpleNamespace(max_scenes=2, interpret=AsyncMock(return_value=(
            {"scenes": [dict(name="游戏", role="primary", confidence=.9)]}, {}
        )))
        args = self.gateway, self.detectors, model, self.now, Mock()
        self.deck.active_since = self.now
        await scenes.update(*args)
        model.interpret.assert_not_awaited()
        self.deck.active_since = self.now - timedelta(minutes=3)
        await scenes.update(*args)
        await scenes.update(*args)
        model.interpret.assert_awaited_once()
        self.assertEqual(model.interpret.call_args.kwargs["focus"]["app"], "Game")
        main = [SemanticThread("开发", "primary"), SemanticThread("其他", "secondary")]
        def visible():
            return [(t.name, t.role) for t in scenes.visible(self.gateway, main, 2)]
        self.assertEqual(visible(), [("开发", "primary"), ("游戏", "secondary")])
        self.deck.status = "AFK"
        self.assertEqual(visible()[1][0], "其他")
        await scenes.update(*args)
        self.assertFalse(scenes.threads)

    async def test_parallel_failure_isolated_and_throttled(self):
        self.add("deck", "Game", 300, 300)
        scenes = ParallelScenes()
        model = SimpleNamespace(max_scenes=2, interpret=AsyncMock(side_effect=TimeoutError))
        logger = Mock()
        for _ in range(2):
            await scenes.update(self.gateway, self.detectors, model, self.now, logger)
        logger.exception.assert_called_once()
        model.interpret.assert_awaited_once()
        main = [SemanticThread("开发", "primary")]
        self.assertEqual(scenes.visible(self.gateway, main, 2), main)

    def test_switch_preserves_recent_and_drops_promoted_secondary(self):
        self.add("pc", "Code", 300, 150)
        self.add("deck", "Game", 150, 150)
        before = self.summary()
        scenes = ParallelScenes()
        scenes.threads["deck"] = SemanticThread("游戏", "secondary", last_active_at=self.now)
        self.gateway.primary = self.deck
        main = [SemanticThread("游戏", "primary")]
        self.assertEqual(scenes.visible(self.gateway, main, 3), main)
        self.assertEqual(before, self.summary())
        self.assertEqual(before[1], {"game": .5, "code": .5})

    def test_incremental_query_clips_ongoing_heartbeat(self):
        self.add("deck", "Game", 1500, 1470)
        self.add("deck", "", 900, 870, away=True)
        self.add("deck", "Game", 180, 180)
        self.add("deck", "", 180, 180, away=True)
        self.assertEqual(self.summary()[0][0]["duration_seconds"], 600)
        self.assertEqual(len(self.detectors["deck"].samples), 1)
        self.assertEqual(len(self.detectors["deck"].afk_intervals), 1)
