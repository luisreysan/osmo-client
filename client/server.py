"""The local web UI: serves the page and a small JSON API on 127.0.0.1 (never on the network)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from camlink import camera as cam, media
from camlink.util import log

from .app import App
from .downloads import open_folder

PAGE_FILE = Path(__file__).resolve().parent / "web" / "index.html"
WEB_FILES = {"/monitor.js": ("monitor.js", "text/javascript; charset=utf-8")}   # other files the page loads
CONTENT_TYPES = {"LRF": "video/mp4", "MP4": "video/mp4", "THM": "image/jpeg", "JPG": "image/jpeg"}


def _builtin_formats(tables: dict, mode: int | None) -> list[tuple[int, int]]:
    if mode == cam.MODE_SLOWMO:
        return [(r, f) for r, f, _ in tables["slowmo"]]
    formats = tables["formats"].get(mode)
    if not formats:
        return []
    by_res = formats.get("fps_by_res", {})
    return [(r, f) for r in formats["res"] for f in by_res.get(r) or cam.LIMITED_FPS.get(r, formats["fps"])]


def interval_label(tenths: int) -> str:
    seconds = tenths / 10
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600:g} h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60:g} min"
    return f"{seconds:g} s"


def duration_label(seconds: int) -> str:
    return "Until stopped" if not seconds else interval_label(seconds * 10)


def exposure_options(app: App) -> dict:
    """Everything the page needs to fill its selectors, for the current capture mode: the tables the camera
    publishes when it does, otherwise the built-in ones (an Osmo Nano's). `key` changes whenever the
    answer would, so the page knows when to ask again."""
    version, caps = app.state.capabilities()
    mode = app.state.capture_mode()
    model = (app.registry.get(app.target) or {}).get("model_id")
    tables = cam.builtin_tables(model)
    pairs = caps.get("camcap_video_format")
    if pairs is None:
        pairs = _builtin_formats(tables, mode)
    rate = lambda code: cam.FRAME_RATES.get(code, code)  # noqa: E731
    order = {res: i for i, res in reversed(list(enumerate(r for r, _ in pairs)))}   # first appearance
    pairs = sorted(pairs, key=lambda p: (order[p[0]], rate(p[1])))
    formats: dict[int, list[int]] = {}
    slowmo = []
    if mode == cam.MODE_SLOWMO:
        slowmo = [{"res": r, "fps": f, "label": cam.slowmo_label(r, f)} for r, f in pairs]
    else:
        for r, f in pairs:
            formats.setdefault(r, []).append(f)
    photo = caps.get("camcap_photo_size") or tables["photo"]
    colors = caps.get("camcap_color_mode")
    if colors is None and mode in (cam.MODE_VIDEO, cam.MODE_SLOWMO):
        colors = tables["colors"]
    low, high = caps.get("camcap_wb") or (cam.WB_KELVIN.start, cam.WB_KELVIN.stop - 1)
    iso = caps.get("camcap_iso")
    if iso is None:
        iso = cam.MODE_ISO.get(mode, cam.DEFAULT_ISO)
    capture_modes = caps.get("camcap_base")
    if capture_modes is None and model == cam.POCKET2:
        capture_modes = cam.POCKET2_MODES
    return {
        "key": f"{version}:{'' if mode is None else mode}:{model}",
        "mode_names": {m: cam.mode_name(m, model) for m in cam.MODES},
        "source": "camera" if caps else "built-in",
        "capture_modes": capture_modes,              # None: not published, show every known mode
        "modes": list(cam.EXPOSURE_MODES),
        "iso": [{"code": c, "value": cam.ISO_VALUES.get(c)} for c in iso],
        "shutter": [{"raw": r, "label": cam.shutter_text(r)} for r in caps.get("camcap_shutter") or cam.SHUTTER_SPEEDS
                    if cam.shutter_text(r)],
        "fps": [{"code": c, "value": v} for c, v in sorted(cam.FRAME_RATES.items(), key=lambda i: i[1])],
        "resolutions": {r: cam.RESOLUTIONS.get(r, f"0x{r:02x}") for r in [*cam.RESOLUTIONS, *formats]},
        "formats": [[r, f] for r, f in formats.items()],     # resolution -> frame rates, current mode
        "slowmo": slowmo,
        "photo_formats": [{"size": s, "ratio": r, "label": cam.photo_label(s, r, model)} for s, r in photo],
        "wb_kelvin": list(range(low, high + 1, 100)),
        # Exposure compensation is a classic command: offered whenever the camera publishes its exposure.
        "ev": [{"thirds": t, "label": cam.ev_label(t)} for t in cam.EV_THIRDS],
        # Image and lapse settings: only what the camera lists for the current capture mode.
        "color_modes": [{"code": c, "label": cam.color_label(c)} for c in colors or []],
        "fov": [{"code": c, "label": cam.fov_label(c)} for c in caps.get("camcap_fov") or []],
        "eis": [{"code": c, "label": cam.eis_label(c)} for c in caps.get("camcap_eis") or []],
        "sharpness": caps.get("camcap_sharpness") or [],
        "denoise": caps.get("camcap_denoise") or [],
        "intervals": [{"tenths": t, "label": interval_label(t)} for t in caps.get("camcap_photo_timer_interval") or []]
        if mode == cam.MODE_TIMELAPSE else [],
        "durations": [{"seconds": d, "label": duration_label(d)} for d in caps.get("camcap_timelapse_duration") or []]
        if mode == cam.MODE_TIMELAPSE else [],
        "hyperlapse": [{"ratio": r, "label": f"{r}×" if r else "Auto"} for r in caps.get("camcap_hyperlapse_ratio") or []]
        if mode == cam.MODE_HYPERLAPSE else [],
    }


def _jpeg(source) -> bytes | None:
    """The latest frame of `source` (the app) as JPEG, encoded once per frame however many pages and
    readers ask for it."""
    with source.frame_cond:
        frame, seq = source.latest_frame, source.frame_seq
    cached = getattr(source, "jpeg_cache", None)
    if cached and cached[0] == seq:
        return cached[1]
    if frame is None:
        return None
    buffer = io.BytesIO()
    frame.to_image().save(buffer, "JPEG", quality=80)
    source.jpeg_cache = (seq, buffer.getvalue())
    return source.jpeg_cache[1]


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows the usual address reuse would let a second copy of the app take the same port without an
    # error, and two copies fight over the camera (one moves its Wi-Fi, the other moves it back).
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], ConnectionError):
            return                          # the page went away while being answered (a closed tab, a skipped image)
        super().handle_error(request, client_address)


def start_server(app: App, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def _json(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _bad(self, error: str) -> None:
            self._json({"ok": False, "error": error}, 400)

        def _tail_int(self) -> int | None:
            try:
                return int(self.path.rsplit("/", 1)[1], 0)
            except ValueError:
                return None

        def _file_query(self) -> tuple[int, str]:
            q = parse_qs(urlsplit(self.path).query)
            return int(q.get("s", ["1"])[0]), q.get("p", [""])[0]

        def _body(self) -> dict:
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

        def _relay_pocket2(self, path: str, filename: str | None = None) -> None:
            """Stream a Pocket 2 file (.JPG / .MP4 / .LRF) over TCP 6001, with HTTP Range support."""
            resolved = app.resolve_pocket2_file(path)
            if resolved is None:
                self.send_error(404)
                return
            handle, data_type, total = resolved
            ctype = CONTENT_TYPES.get(path.rsplit(".", 1)[-1].upper(), "application/octet-stream")
            if total is None:
                data = app.fetch_pocket2_range(handle, data_type, 0, 0xFFFFFFFF)
                if data is None:
                    self.send_error(502, "the camera is not responding")
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                if filename:
                    self.send_header("Content-Disposition", f'attachment; filename="{Path(filename).name}"')
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(data)
                return
            start, end, partial = 0, total - 1, False
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                spec = rng[6:].split(",", 1)[0].strip()
                lo, _, hi = spec.partition("-")
                try:
                    if not lo and hi:
                        start = max(0, total - int(hi))
                    else:
                        start = int(lo)
                        if hi:
                            end = min(int(hi), total - 1)
                except ValueError:
                    self.send_error(416)
                    return
                if start < 0 or start >= total or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.end_headers()
                    return
                partial = True
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{Path(filename).name}"')
            self.end_headers()
            pos = start
            while pos <= end:
                want = min(512 << 10, end - pos + 1)
                chunk = app.fetch_pocket2_range(handle, data_type, pos, want)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except OSError:
                    break
                pos += len(chunk)
                if len(chunk) < want:
                    break

        def _relay(self, storage: int, path: str, filename: str | None = None) -> None:
            """Relay a camera file (Range passes through, so the <video> preview can seek)."""
            if app.pocket_model() == cam.POCKET2:
                self._relay_pocket2(path, filename)
                return
            headers = {"Range": self.headers["Range"]} if self.headers.get("Range") else {}
            try:
                upstream = urllib.request.urlopen(urllib.request.Request(media.http_url(storage, path, app.camera_host),
                                                                         headers=headers),
                                                  timeout=10)
            except urllib.error.HTTPError as error:
                self.send_error(error.code)
                return
            except (urllib.error.URLError, OSError):
                self.send_error(502, "the camera is not responding")
                return
            with upstream:
                self.send_response(upstream.status)
                ctype = CONTENT_TYPES.get(path.rsplit(".", 1)[-1].upper())
                self.send_header("Content-Type", ctype or upstream.headers.get("Content-Type", "application/octet-stream"))
                for name in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified"):
                    if upstream.headers.get(name):
                        self.send_header(name, upstream.headers[name])
                if filename:
                    self.send_header("Content-Disposition", f'attachment; filename="{Path(filename).name}"')
                self.end_headers()
                with contextlib.suppress(OSError):
                    while chunk := upstream.read(1 << 16):
                        self.wfile.write(chunk)

        def _stream(self, source=app) -> None:
            """Live view as MJPEG (the active camera's, or a Multiview tile's)."""
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = -1
            while True:
                if source is not app and app.tiles.get(source.address) is not source:
                    return                   # the camera was removed from Multiview
                with source.frame_cond:
                    source.frame_cond.wait_for(lambda: source.frame_seq != last, timeout=2)
                    last = source.frame_seq
                jpeg = _jpeg(source)
                if jpeg is None:
                    continue
                try:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpeg) + jpeg + b"\r\n")
                except OSError:
                    return

        # ---- POST: actions
        def do_POST(self) -> None:  # noqa: C901 - one flat route table reads best here
            path = self.path
            if path == "/api/record/start":
                self._json(app.record(True))
            elif path == "/api/record/stop":
                self._json(app.record(False))
            elif path == "/api/photo":
                self._json(app.take_photo())
            elif path == "/api/link/on":
                app.want_link.set()
                self._json({"ok": True})
            elif path == "/api/link/off":
                self._json(app.disconnect())
            elif path.startswith("/api/mode/"):
                mode = self._tail_int()
                if mode not in cam.MODES:
                    self._bad("unknown capture mode")
                else:
                    self._json(app.set_capture_mode(mode))
            elif path.startswith("/api/exposure/"):
                mode = cam.EXPOSURE_MODES.get(path.rsplit("/", 1)[1])
                if mode is None:
                    self._bad("expected auto or manual")
                else:
                    self._json(app.set_setting(0x1E, bytes((mode, 0))))
            elif path.startswith("/api/iso/"):
                code = self._tail_int()
                if code not in [o["code"] for o in exposure_options(app)["iso"]]:
                    self._bad("ISO not available in this capture mode")
                else:
                    self._json(app.set_setting(0x2A, bytes((code,))))
            elif path.startswith("/api/shutter/"):
                raw = self._tail_int()
                if raw not in [o["raw"] for o in exposure_options(app)["shutter"]]:
                    self._bad("shutter speed not available in this capture mode")
                else:
                    self._json(app.set_setting(0x28, cam.shutter_payload(raw)))
            elif path.startswith("/api/fps/"):
                code = self._tail_int()
                if code not in cam.FRAME_RATES:
                    self._bad("unknown frame rate")
                else:
                    self._json(app.set_frame_rate(code))
            elif path == "/api/video-format":
                try:
                    body = self._body()
                    res, fps = int(body["res"]), int(body["fps"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {res, fps}")
                    return
                options = exposure_options(app)
                valid = ({"res": res, "fps": fps} in [{"res": o["res"], "fps": o["fps"]} for o in options["slowmo"]]
                         or fps in dict(options["formats"]).get(res, []))
                if not valid:
                    self._bad("format not available in this capture mode")
                else:
                    self._json(app.set_video_format(res, fps))
            elif path == "/api/photo-format":
                try:
                    body = self._body()
                    size, ratio = int(body["size"]), int(body["ratio"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {size, ratio}")
                    return
                if {"size": size, "ratio": ratio} not in [{"size": o["size"], "ratio": o["ratio"]}
                                                          for o in exposure_options(app)["photo_formats"]]:
                    self._bad("unknown photo format")
                else:
                    self._json(app.set_setting(0x12, bytes((size, ratio))))
            elif path == "/api/wb":
                try:
                    body = self._body()
                    manual = body["mode"] == "manual"
                    kelvin = int(body["kelvin"]) if body.get("kelvin") is not None else None
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {mode: auto|manual, kelvin}")
                    return
                kelvins = exposure_options(app)["wb_kelvin"]
                if kelvin is not None and kelvin not in kelvins:
                    self._bad(f"colour temperature out of range ({kelvins[0]}-{kelvins[-1]} K)")
                else:
                    self._json(app.set_white_balance(manual, kelvin))
            elif path.startswith("/api/ev/"):
                thirds = self._tail_int()
                if thirds not in cam.EV_THIRDS:
                    self._bad("exposure compensation is -9 to +9 thirds of a stop")
                else:
                    self._json(app.set_setting(0x2E, bytes((cam.EV_ZERO + thirds,))))
            elif path in ("/api/gimbal", "/api/gimbal/stick", "/api/zoom"):
                if app.pocket_model() is None:
                    self._bad("only on Osmo Pocket cameras")
                    return
                try:
                    body = self._body()
                    if path == "/api/gimbal/stick":
                        app.set_stick(float(body.get("tilt", 0)), float(body.get("pan", 0)))
                        self._json({"ok": True})
                    elif path == "/api/gimbal":
                        self._json(app.gimbal(str(body["action"]), body.get("value")))
                    elif body.get("factor") is not None:
                        factor = float(body["factor"])
                        stops = cam.ZOOM_STOPS.get(app.pocket_model(), [1])
                        if not 1 <= factor <= max(stops):
                            self._bad(f"zoom goes from 1x to {max(stops)}x")
                        else:
                            self._json(app.zoom_to(factor))
                    else:
                        move = body.get("move")
                        if move not in ("in", "out", "stop"):
                            self._bad("expected {factor} or {move: in|out|stop}")
                        else:
                            self._json(app.zoom_move(None if move == "stop" else move))
                except (ValueError, KeyError, TypeError):
                    self._bad("bad request")
            elif path == "/api/image":
                try:
                    body = self._body()
                    name, value = str(body["name"]), int(body["value"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {name, value}")
                    return
                options = exposure_options(app)
                offered = {"color": [o["code"] for o in options["color_modes"]], "fov": [o["code"] for o in options["fov"]],
                           "eis": [o["code"] for o in options["eis"]], "sharpness": options["sharpness"],
                           "denoise": options["denoise"]}.get(name)
                if offered is None or value not in offered:
                    self._bad(f"{name} {value} is not offered in this capture mode")
                elif name == "color":
                    app.video_grace = time.monotonic() + 8
                    self._json(app.request(0x02, 0x42, bytes((value,))))
                elif name in ("fov", "eis"):
                    self._json(app.set_parameter(cam.PARAM_FOV if name == "fov" else cam.PARAM_EIS, value))
                else:
                    cmd_id = cam.SHARPNESS_SET if name == "sharpness" else cam.DENOISE_SET
                    self._json(app.request(0x02, cmd_id, bytes((value & 0xFF,))))
            elif path == "/api/lapse":
                try:
                    body = self._body()
                    values = {k: int(body[k]) for k in ("interval", "duration", "ratio") if body.get(k) is not None}
                except (ValueError, TypeError):
                    self._bad("expected {interval} / {duration} / {ratio}")
                    return
                options = exposure_options(app)
                if "ratio" in values:
                    if values["ratio"] not in [o["ratio"] for o in options["hyperlapse"]]:
                        self._bad("hyperlapse speed not offered (switch to Hyperlapse first)")
                    else:
                        self._json(app.set_hyperlapse(values["ratio"]))
                elif ("interval" in values and values["interval"] not in [o["tenths"] for o in options["intervals"]]) or                         ("duration" in values and values["duration"] not in [o["seconds"] for o in options["durations"]]):
                    self._bad("timelapse setting not offered (switch to Timelapse first)")
                elif values:
                    self._json(app.set_timelapse(values.get("interval"), values.get("duration")))
                else:
                    self._bad("nothing to set")
            elif path in ("/api/cameras/connect", "/api/cameras/forget"):
                try:
                    address = str(self._body()["address"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {address}")
                    return
                if path.endswith("connect"):
                    self._json(app.select(address))
                else:
                    app.forget(address)
                    self._json({"ok": True})
            elif path == "/api/cameras/network":
                try:
                    body = self._body()
                    address = str(body["address"])
                    ssid = str(body["ssid"]).strip() if body.get("ssid") else None
                    password = str(body["password"]) if body.get("password") is not None else None
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {address, ssid, password}")
                    return
                self._json(app.set_network(address, ssid, password))
            elif path in ("/api/multiview/add", "/api/multiview/remove"):
                try:
                    address = str(self._body()["address"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {address}")
                    return
                self._json(app.add_tile(address) if path.endswith("add") else app.remove_tile(address))
            elif path == "/api/multiview/record":
                try:
                    body = self._body()
                    start = bool(body["start"])
                    address = str(body["address"]).upper() if body.get("address") else None
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {start, address?}")
                    return
                if address is None:
                    self._json(app.record_all(start))
                elif address in app.tiles:
                    self._json(app.tiles[address].record(start))
                elif address == app.target:
                    self._json(app.record_video(start))   # the active camera's own button
                else:
                    self._bad("that camera is not in Multiview")
            elif path == "/api/multiview/mode":
                try:
                    body = self._body()
                    address, mode = str(body["address"]).upper(), int(body["mode"])
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {address, mode}")
                    return
                if mode not in cam.MODES:
                    self._bad("unknown capture mode")
                elif address in app.tiles:
                    self._json(app.tiles[address].set_mode(mode))
                elif address == app.target:
                    self._json(app.set_capture_mode(mode))
                else:
                    self._bad("that camera is not in Multiview")
            elif path == "/api/cameras/scan":
                if app.loop is not None and app.link == "on":
                    asyncio.run_coroutine_threadsafe(app.quick_scan(), app.loop)
                self._json({"ok": True})
            elif path in ("/api/media/mode/on", "/api/media/mode/off"):
                self._json(app.set_media_hold(path.endswith("/on")))
            elif path == "/api/media/refresh":
                self._json(app.refresh_media())
            elif path == "/api/media/download":
                try:
                    items = self._body()["items"]
                    added = [app.downloader.add(int(i["storage"]), str(i["path"]), str(i["name"]), int(i["size"]))
                             for i in items]
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {items: [{storage, path, name, size}]}")
                    return
                self._json({"ok": True, "queued": len(added)})
            elif path in ("/api/media/favourite", "/api/media/delete"):
                try:
                    body = self._body()
                    if path.endswith("favourite"):
                        storage, file_path, on = int(body["storage"]), str(body["path"]), bool(body["on"])
                    else:
                        items = [(int(i["storage"]), str(i["path"])) for i in body["items"]]
                except (ValueError, KeyError, TypeError):
                    self._bad("expected {storage, path, on} / {items: [{storage, path}]}")
                    return
                if path.endswith("favourite"):
                    self._json(app.set_favourite(storage, file_path, on))
                else:
                    self._json(app.delete_files(items))
            elif path.startswith("/api/media/cancel/"):
                app.downloader.cancel(self._tail_int() or 0)
                self._json({"ok": True})
            elif path == "/api/media/clear":
                app.downloader.clear_finished()
                self._json({"ok": True})
            elif path == "/api/media/open-folder":
                folder = app.downloader.folder
                folder.mkdir(parents=True, exist_ok=True)
                try:
                    open_folder(folder)
                except OSError as error:      # no file manager to hand it to (xdg-open missing...)
                    self._json({"ok": False, "error": f"could not open {folder}: {error}"})
                    return
                self._json({"ok": True})
            else:
                self.send_error(404)

        # ---- GET: page, state, files, live view
        def do_GET(self) -> None:
            path = self.path
            if path == "/" or path in WEB_FILES:
                name, ctype = WEB_FILES.get(path, ("index.html", "text/html; charset=utf-8"))
                body = (PAGE_FILE.parent / name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/status":
                self._json(app.status())
            elif path == "/api/topics":
                self._json(app.state.topics_snapshot())
            elif path == "/api/cameras":
                self._json(app.cameras_snapshot())
            elif path == "/api/exposure/options":
                self._json(exposure_options(app))
            elif path == "/api/media":
                self._json(app.media_snapshot())
            elif path == "/api/media/downloads":
                self._json({"items": app.downloader.snapshot(), "folder": str(app.downloader.folder)})
            elif path.startswith("/api/media/thumb"):
                data = app.thumbnail(*self._file_query())
                if data is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            elif path.startswith("/api/media/view"):
                self._relay(*self._file_query())
            elif path.startswith("/api/media/file"):
                storage, file_path = self._file_query()
                self._relay(storage, file_path, filename=file_path.rsplit("/", 1)[-1])
            elif path.startswith("/stream/tile/"):
                tile = app.tiles.get(unquote(urlsplit(path).path.rsplit("/", 1)[1]).upper())
                if tile is None:
                    self.send_error(404)
                    return
                self._stream(tile)
            elif path.startswith("/stream"):
                self._stream()
            elif path == "/api/multiview":
                self._json(app.multiview_snapshot())
            elif path.startswith("/frame.jpg"):
                jpeg = _jpeg(app)
                if jpeg is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(jpeg)))
                self.end_headers()
                self.wfile.write(jpeg)
            else:
                self.send_error(404)

    server = _Server(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="web").start()
    log(f"Osmo Client: http://127.0.0.1:{port}/")
    return server
