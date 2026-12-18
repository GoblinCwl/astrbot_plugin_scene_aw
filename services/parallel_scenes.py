from .state_store import SemanticThread


class ParallelScenes:
    """Keep other devices' interpretations out of the primary detector's state."""

    def __init__(self):
        self.threads = {}

    @staticmethod
    def candidates(gateway):
        return [
            device for device in gateway.devices
            if device is not gateway.primary and device.mode == "active"
            and device.status == "ACTIVE" and not device.error and device.active_since
        ]

    def visible(self, gateway, threads, limit):
        primary = next((t for t in threads if t.role == "primary"), None)
        if not primary or not gateway.primary:
            return []
        result = {primary.name.casefold(): primary}
        for device in self.candidates(gateway):
            thread = self.threads.get(device.name.casefold())
            if thread and thread.last_active_at >= device.active_since:
                result.setdefault(thread.name.casefold(), thread)
        for thread in threads:
            if thread.role == "secondary":
                result.setdefault(thread.name.casefold(), thread)
        return list(result.values())[:limit]

    async def update(self, gateway, detectors, interpreter, now, logger):
        candidates = self.candidates(gateway)
        updated = {}
        if not gateway.primary or interpreter.max_scenes < 2:
            self.threads.clear()
            return
        for device in candidates:
            key = device.name.casefold()
            detector = detectors.get(key)
            if detector is None or (now - device.active_since).total_seconds() < detector.hold_seconds:
                continue
            old = self.threads.get(key)
            if old and old.last_active_at < device.active_since:
                old = None
            if old:
                updated[key] = old
            else:
                detector.candidate_since = device.active_since
            ready, _ = detector.should_interpret(has_scene=bool(old), afk=False)
            if not ready:
                continue
            segments = detector.activity_segments(now)
            clusters = detector.activity_clusters(now)
            if not segments or not clusters:
                updated.pop(key, None)
                continue
            focus = segments[-1]
            try:
                result, _ = await interpreter.interpret(
                    category_summary=clusters, recent_activity=segments,
                    focus={**focus, "duration_seconds": focus["active_seconds"]},
                    communication=detector.communication_summary(now),
                    enhanced_events=[], reason="parallel_device",
                )
                if not result:
                    detector.last_llm_at = now
                    continue
                item = result["scenes"][0]
                started = old.started_at if old and old.name == item["name"] else now
                updated[key] = SemanticThread(
                    name=item["name"], role="secondary", confidence=item["confidence"],
                    started_at=started, last_active_at=now,
                )
                detector.mark_interpreted()
            except Exception:
                detector.last_llm_at = now
                logger.exception("[scene_aw] parallel scene failed for %s", device.name)
        self.threads = updated
