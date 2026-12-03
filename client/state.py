"""Everything the camera reports, parsed, with a thread-safe snapshot for the web UI."""

from __future__ import annotations

import threading
import time

from camlink import camera as cam


class CameraState:
    def __init__(self, model_id: int | None = None) -> None:
        self._lock = threading.Lock()
        self.model_id = model_id
        self.connected = False
        self.status: dict | None = None     # last 02/80 push
        self.storage: dict | None = None    # last storage counters outside playback (playback zeroes them)
        self.raw_status = b""
        self.shot_params: dict | None = None  # last 02/81 push (Osmo Pocket 2 exposure + submodes)
        self._pocket2_mode: int | None = None
        self.battery: dict | None = None
        self.stores: dict[str, dict] = {}    # 02/DC: storage by store (sd / internal), last non-zero values
        self.attitude: dict | None = None   # Osmo Pocket gimbal (04/05 push)
        self.facing: str | None = None      # Osmo Pocket 3: "you" / "away" (04/27 push)
        self.last_facing = 0.0
        self.last_attitude = 0.0
        self.topics: dict[str, dict] = {}   # name -> {data, count, t}
        self.caps: dict[str, object] = {}   # capability topic -> decoded table (for the current capture mode)
        self.caps_version = 0               # bumped whenever a table changes
        self.settings: dict | None = None   # exposure / format read back from the camera
        self.last_status = 0.0
        self.last_shot_params = 0.0
        self.last_battery = 0.0
        self.last_settings = 0.0

    def update_status(self, payload: bytes) -> None:
        status = cam.parse_status(payload)
        if status is None:
            return
        with self._lock:
            self.status = status
            self.raw_status = bytes(payload)
            if not status["playback"] and status["total_mb"]:
                self.storage = {k: status[k] for k in ("total_mb", "free_mb", "shots_left", "time_left")}
            self.last_status = time.monotonic()

    def update_battery(self, payload: bytes) -> None:
        battery = cam.parse_battery(payload)
        if battery is None:
            return
        with self._lock:
            self.battery = battery
            self.last_battery = time.monotonic()

    def update_battery_center(self, payload: bytes) -> None:
        battery = cam.parse_battery_center(payload)
        if battery is None:
            return
        with self._lock:
            self.battery = battery
            self.last_battery = time.monotonic()

    def update_shot_params(self, payload: bytes) -> None:
        shot = cam.parse_shot_params(payload)
        if shot is None:
            return
        with self._lock:
            self.shot_params = shot
            self.last_shot_params = time.monotonic()

    def update_attitude(self, payload: bytes) -> None:
        attitude = cam.parse_attitude(bytes(payload))
        if attitude is not None:
            with self._lock:
                self.attitude, self.last_attitude = attitude, time.monotonic()

    def update_facing(self, payload: bytes) -> None:
        if len(payload) > 2:
            with self._lock:
                self.facing = "you" if payload[2] & 0x40 else "away"
                self.last_facing = time.monotonic()

    def facing_now(self) -> str | None:
        """Which way an Osmo Pocket 3 faces: "you" (turned 180°) or "away", while it reports it."""
        with self._lock:
            return self.facing if time.monotonic() - self.last_facing < 2 else None

    def gimbal(self) -> dict | None:
        """The gimbal's attitude while the camera reports it (Osmo Pocket)."""
        with self._lock:
            return self.attitude if self.attitude and time.monotonic() - self.last_attitude < 2 else None

    def zoom(self) -> float | None:
        with self._lock:
            z = self._topic("cam_lens_state", cam.zoom_from_lens_state)
            if z is not None:
                return z
            if self.shot_params is not None and time.monotonic() - self.last_shot_params <= 5:
                return self.shot_params.get("zoom")
            return None

    def update_stores(self, payload: bytes) -> None:
        """02/DC. In playback the camera reports zeros for the microSD: keep the last real values."""
        stores = cam.parse_storage(payload)
        if stores is None:
            return
        with self._lock:
            for name, store in stores.items():
                if store["total_mb"]:
                    self.stores[name] = store

    def update_topic(self, payload: bytes) -> None:
        parsed = cam.parse_topic(bytes(payload))
        if parsed is None:
            return
        name, data = parsed
        table = cam.parse_capability(name, data) if name in cam.CAPABILITY_TOPICS else None
        with self._lock:
            topic = self.topics.setdefault(name, {"count": 0})
            topic.update(data=data, t=time.monotonic())
            topic["count"] += 1
            if table is not None and self.caps.get(name) != table:
                self.caps[name] = table
                self.caps_version += 1
            elif table is None and data[:1] == b"\x00" and name in self.caps:
                del self.caps[name]           # not offered in the new capture mode
                self.caps_version += 1

    def capabilities(self) -> tuple[int, dict]:
        with self._lock:
            return self.caps_version, dict(self.caps)

    def update_settings(self, settings: dict) -> None:
        with self._lock:
            self.settings = settings
            self.last_settings = time.monotonic()

    def _capture_mode_locked(self) -> int | None:
        if not self.status:
            return None
        if self.model_id == cam.POCKET2:
            mode = cam.pocket2_capture_mode(self.status["work_mode"], self.shot_params)
            if mode is not None:
                self._pocket2_mode = mode
                return mode
            return self._pocket2_mode if self._pocket2_mode is not None else cam.MODE_VIDEO
        return self.status["capture_mode"]

    def capture_mode(self) -> int | None:
        with self._lock:
            return self._capture_mode_locked()

    def _recent(self, flag: str) -> bool:
        with self._lock:
            return bool(self.status and self.status[flag] and time.monotonic() - self.last_status < 2)

    def work_mode(self) -> int | None:
        with self._lock:
            return self.status["work_mode"] if self.status else None

    def in_playback(self) -> bool:
        return self._recent("playback")

    def in_media_mode(self) -> bool:
        if self.model_id == cam.POCKET2:
            with self._lock:
                return bool(self.status and self.status["work_mode"] == 7 and time.monotonic() - self.last_status < 2)
        return self._recent("media_mode")

    def _exposure(self, now: float) -> dict | None:
        topic = self.topics.get("cam_expo_param")
        if topic and now - topic["t"] <= 5:
            return cam.exposure_from_topic(topic["data"])
        if self.shot_params is not None and now - self.last_shot_params <= 5:
            return {k: self.shot_params[k] for k in ("iso", "shutter", "ev", "meter")}
        return None

    def _topic(self, name: str, parse):
        """A topic the camera pushes only when it changes (and once on subscribing): no age limit."""
        topic = self.topics.get(name)
        return parse(topic["data"]) if topic else None

    def _image_locked(self, now: float) -> dict | None:
        image = self._topic("cam_image_effect", cam.image_from_topic)
        if image is not None:
            return image
        if self.shot_params is not None and now - self.last_shot_params <= 5:
            color = self.shot_params["color"]
            return {"color": color, "log": color in cam.LOG_COLOR_MODES}
        return None

    def _lapse_locked(self, now: float) -> dict | None:
        lapse = self._topic("cam_lapse_param", cam.lapse_from_topic)
        if lapse is not None:
            return lapse
        if self.shot_params is not None and now - self.last_shot_params <= 5:
            return self.shot_params.get("lapse")
        return None

    def lapse(self) -> dict | None:
        with self._lock:
            return self._lapse_locked(time.monotonic())

    @staticmethod
    def _quality(mode: int, storage: dict) -> tuple[str | None, float | None]:
        free = storage["free_mb"]
        if mode in cam.PHOTO_MODES:
            shots = storage["shots_left"]
            return (cam.match_rate(free / shots, cam.PHOTO_RATES) if shots else None), None
        table = cam.RATE_TABLES.get(mode)
        if table is None or not storage["time_left"]:
            return None, None
        rate = free / storage["time_left"]
        return cam.match_rate(rate, table), round(rate * 8)

    def snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            fresh = self.status is not None and now - self.last_status < 3
            status = self.status if fresh else None
            snap = {
                "connected": self.connected,
                "fresh": fresh,
                "record": None,
                "capture_mode": None,
                "capture_mode_name": None,
                "photo_mode": False,
                "playback": False,
                "media_mode": False,
                "storage": None,
                "battery": self.battery if now - self.last_battery < 10 else None,
                "exposure": self._exposure(now),
                "image": self._image_locked(now),
                "lapse": self._lapse_locked(now),
                "stores": dict(self.stores),
                "settings": self.settings if self.connected and now - self.last_settings < 10 else None,
                "raw_status": self.raw_status.hex() if fresh else "",
                "topics": len(self.topics),
                "caps_version": self.caps_version,
            }
            if status:
                mode = self._capture_mode_locked()
                snap["record"] = {"state": cam.RECORD_STATES[status["record_state"]], "elapsed": status["elapsed"],
                                  "storing": status["storing"], "photo_busy": status["photo_busy"]}
                snap.update(capture_mode=mode, capture_mode_name=cam.MODES.get(mode, f"0x{mode:02x}") if mode is not None else None,
                            photo_mode=mode in cam.PHOTO_MODES, playback=status["playback"],
                            media_mode=status["media_mode"])
            if status and self.storage:
                mode = snap["capture_mode"]
                quality, bitrate = self._quality(mode, self.storage)
                settings = snap["settings"]
                if settings and mode == cam.MODE_SLOWMO and settings.get("fps_code") in (7, 8):
                    quality = cam.slowmo_label(settings["resolution_code"], settings["fps_code"])
                elif settings and mode in cam.RATE_TABLES:
                    # The bitrate tables were measured at 24-30 fps; faster rates use a higher bitrate and
                    # would be mislabelled, so prefer the resolution the camera reports.
                    if settings.get("resolution"):
                        quality = settings["resolution"]
                    elif (settings.get("fps") or 25) > 30:
                        quality = None
                snap["storage"] = dict(self.storage, quality=quality, bitrate=bitrate)
            return snap

    def topics_snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            return {name: {"data": t["data"].hex(), "count": t["count"], "age": round(now - t["t"], 1)}
                    for name, t in sorted(self.topics.items())}
