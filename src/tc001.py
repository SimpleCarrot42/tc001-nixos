#!/usr/bin/env python3
"""TOPDON TC001 (USB 2bdf:0102, Hik/TM32 class) thermal camera tools for Linux.

Read-only with respect to the camera: only standard UVC video streaming and
format selection through v4l2-ctl. No vendor control transfers are sent.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

import numpy as np
from PIL import Image, ImageDraw

USB_VID = "2bdf"
USB_PID = "0102"

# Camera modes, verified against this unit (TC001N-class, UVC 1.10).
WIDTH, HEIGHT = 256, 192
V4L2_WIDTH, V4L2_HEIGHT = 4, 12305
FRAME_SIZE = 98440          # 136-byte header + 256*192 little-endian uint16
HEADER_SIZE = 136
MAGIC = 0x70827773
MARKER = 0xAABBCCDD
FPS = 25
TEMP_SCALE = 64.0
TEMP_OFFSET = 50.0          # T_C = raw / 64 - 50.0

_MAGIC_BYTES = struct.pack("<I", MAGIC)
_MARKER_BYTES = struct.pack("<I", MARKER)
_SYSFS_VIDEO = Path("/sys/class/video4linux")
_PALETTE_NAMES = ("ironbow", "white-hot", "black-hot")
_IRONBOW_STOPS = [
    (0.00, (0, 0, 0)),
    (0.15, (25, 0, 80)),
    (0.35, (125, 0, 140)),
    (0.55, (215, 35, 80)),
    (0.75, (255, 140, 0)),
    (0.90, (255, 230, 60)),
    (1.00, (255, 255, 255)),
]
_LUTS: dict[str, np.ndarray] = {}


class CameraError(RuntimeError):
    pass


@dataclass(frozen=True)
class Camera:
    device: str
    serial: str
    usb_path: str


def _usb_parent(start: Path) -> Path | None:
    try:
        p = start.resolve()
    except OSError:
        return None
    while p != p.parent:
        if (p / "idVendor").is_file():
            return p
        p = p.parent
    return None


def find_cameras() -> list[Camera]:
    """Find capture nodes belonging to USB 2bdf:0102 by walking sysfs."""
    found: list[Camera] = []
    try:
        entries = sorted(
            _SYSFS_VIDEO.glob("video*"),
            key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 1 << 30,
        )
    except OSError:
        return found
    for entry in entries:
        try:
            if (entry / "index").read_text().strip() != "0":
                continue
        except OSError:
            continue
        usb = _usb_parent(entry / "device")
        if usb is None:
            continue
        try:
            vid = (usb / "idVendor").read_text().strip().lower()
            pid = (usb / "idProduct").read_text().strip().lower()
            serial = (usb / "serial").read_text().strip()
        except OSError:
            continue
        if vid == USB_VID and pid == USB_PID:
            found.append(Camera(f"/dev/{entry.name}", serial, str(usb)))
    return found


def resolve_camera(device: str | None = None) -> Camera:
    if device:
        if not Path(device).exists():
            raise CameraError(f"video device {device} does not exist")
        return Camera(device, "unknown", "")
    cameras = find_cameras()
    if not cameras:
        raise CameraError(
            "TOPDON TC001 (USB 2bdf:0102) not found. Check the USB connection "
            "with `lsusb`; the camera should show as 2bdf:0102 USB Camera."
        )
    return cameras[0]


def decode_frame(frame: bytes) -> np.ndarray | None:
    """Return a 192x256 float32 Celsius array, or None for a non-temperature frame."""
    if len(frame) != FRAME_SIZE:
        return None
    if frame[:4] != _MAGIC_BYTES or frame[HEADER_SIZE - 4 : HEADER_SIZE] != _MARKER_BYTES:
        return None
    raw = np.frombuffer(frame, dtype="<u2", offset=HEADER_SIZE, count=WIDTH * HEIGHT)
    return raw.reshape(HEIGHT, WIDTH).astype(np.float32) / TEMP_SCALE - TEMP_OFFSET


class FrameReader:
    """Split a byte stream into validated 98,440-byte camera frames.

    v4l2-ctl normally yields whole frames. If bytes are lost, resynchronise on
    the header magic plus the marker at byte 132 instead of returning corrupt data.
    """

    def __init__(self, stream) -> None:
        self.stream = stream
        self.buf = bytearray()

    def frames(self) -> Iterator[bytes]:
        while True:
            want = FRAME_SIZE - len(self.buf)
            if want > 0:
                chunk = self.stream.read(want)
                if not chunk:
                    return
                self.buf += chunk
                if len(self.buf) < FRAME_SIZE:
                    continue
            if self.buf[:4] == _MAGIC_BYTES and self.buf[132:136] == _MARKER_BYTES:
                yield bytes(self.buf[:FRAME_SIZE])
                del self.buf[:FRAME_SIZE]
                continue
            # Misaligned or corrupt: look for the next possible frame start.
            i = self.buf.find(_MAGIC_BYTES, 1)
            while i >= 0 and i + HEADER_SIZE <= len(self.buf):
                if self.buf[i + 132 : i + 136] == _MARKER_BYTES:
                    break
                i = self.buf.find(_MAGIC_BYTES, i + 1)
            if i > 0:
                del self.buf[:i]
            elif i < 0:
                del self.buf[: max(0, len(self.buf) - 3)]
            else:
                del self.buf[:1]
            if i >= 0 and i + HEADER_SIZE > len(self.buf):
                # Keep the candidate start; incomplete header, wait for more bytes.
                continue


def capture_command(device: str, count: int | None = None) -> list[str]:
    cmd = [
        "v4l2-ctl",
        "-d",
        device,
        f"--set-fmt-video=width={V4L2_WIDTH},height={V4L2_HEIGHT},pixelformat=YUYV",
        "--stream-mmap",
    ]
    if count is not None:
        cmd.append(f"--stream-count={count}")
    cmd += ["--stream-to=-"]
    return cmd


def _v4l2_error(device: str, returncode: int, stderr: bytes) -> CameraError:
    text = stderr.decode(errors="replace").strip()
    if "Permission denied" in text or "Permission denied" in text.lower():
        hint = (
            "Permission denied opening the camera. Log in on the local seat, "
            "or add your user to the video group (NixOS: users.users.<name>.extraGroups = [ \"video\" ];)."
        )
    elif "Device or resource busy" in text:
        hint = "The camera is busy: close other viewers or browser tabs using it, then retry."
    elif "No such device" in text or "No such file" in text:
        hint = "The camera was disconnected. Replug it and retry."
    else:
        lines = [line for line in text.splitlines() if line.strip()]
        hint = f"v4l2-ctl exited with status {returncode}" + (f": {lines[-1]}" if lines else "")
    return CameraError(f"{hint} (device {device})")


def read_frames(device: str, count: int = 2, timeout: float = 12.0) -> list[bytes]:
    """Capture a few frames synchronously (for check and snapshot)."""
    try:
        result = subprocess.run(
            capture_command(device, count),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CameraError("v4l2-ctl not found in PATH (Nix: add pkgs.v4l-utils)") from exc
    except subprocess.TimeoutExpired as exc:
        raise CameraError(
            f"timed out after {timeout:g}s waiting for frames from {device}; "
            "is another program using the camera?"
        ) from exc
    frames = list(FrameReader(io.BytesIO(result.stdout)).frames())
    if result.returncode != 0 or not frames:
        raise _v4l2_error(device, result.returncode, result.stderr)
    return frames


def live_frames(device: str) -> Iterator[bytes]:
    """Yield validated frames until the process is stopped or the camera leaves."""
    try:
        proc = subprocess.Popen(
            capture_command(device),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise CameraError("v4l2-ctl not found in PATH (Nix: add pkgs.v4l-utils)") from exc
    assert proc.stdout is not None
    try:
        yield from FrameReader(proc.stdout).frames()
    finally:
        _terminate(proc)


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def palette_lut(name: str) -> np.ndarray:
    if name not in _PALETTE_NAMES:
        raise ValueError(f"unknown palette {name!r}; choose from {', '.join(_PALETTE_NAMES)}")
    if name not in _LUTS:
        x = np.linspace(0.0, 1.0, 256)
        if name == "white-hot":
            g = (x * 255 + 0.5).astype(np.uint8)
            lut = np.stack([g, g, g], axis=1)
        elif name == "black-hot":
            g = ((1.0 - x) * 255 + 0.5).astype(np.uint8)
            lut = np.stack([g, g, g], axis=1)
        else:
            stops = np.array([p for p, _ in _IRONBOW_STOPS], dtype=np.float64)
            cols = np.array([c for _, c in _IRONBOW_STOPS], dtype=np.float64)
            lut = np.stack(
                [np.interp(x, stops, cols[:, ch]) for ch in range(3)], axis=1
            ).round().astype(np.uint8)
        _LUTS[name] = lut
    return _LUTS[name]


def orientation(temp: np.ndarray, rotate: int) -> np.ndarray:
    return np.rot90(temp, ((rotate // 90) % 4))


def stats(temp: np.ndarray, rotate: int = 0) -> dict[str, float]:
    a = orientation(temp, rotate)
    return {
        "min": float(a.min()),
        "max": float(a.max()),
        "center": float(a[a.shape[0] // 2, a.shape[1] // 2]),
        "mean": float(a.mean()),
    }


def render_thermal(
    temp: np.ndarray,
    palette: str = "ironbow",
    rotate: int = 0,
    scale: int = 3,
    marks: bool = True,
    lo_hi: tuple[float, float] | None = None,
) -> Image.Image:
    """Render a Celsius plane to an RGB image (auto-contrast unless lo_hi is given)."""
    a = orientation(temp, rotate)
    if lo_hi is None:
        lo, hi = np.percentile(a, [1.0, 99.0])
        lo, hi = float(lo), float(hi)
        if hi - lo < 1.0:
            hi = lo + 1.0
    else:
        lo, hi = lo_hi
    norm = np.clip((a - lo) / (hi - lo), 0.0, 1.0)
    rgb = palette_lut(palette)[(norm * 255 + 0.5).astype(np.uint8)]
    h, w = a.shape
    img = Image.fromarray(rgb, "RGB").resize(
        (w * scale, h * scale), Image.Resampling.BILINEAR
    )
    if marks:
        draw = ImageDraw.Draw(img)

        def dot(y: int, x: int, colour: tuple[int, int, int]) -> None:
            cx, cy = x * scale + scale // 2, y * scale + scale // 2
            r = 6
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(0, 0, 0), width=4)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=colour, width=2)

        hot_y, hot_x = np.unravel_index(int(a.argmax()), a.shape)
        cold_y, cold_x = np.unravel_index(int(a.argmin()), a.shape)
        dot(int(hot_y), int(hot_x), (255, 60, 60))
        dot(int(cold_y), int(cold_x), (0, 210, 255))
        cx, cy = w // 2 * scale + scale // 2, h // 2 * scale + scale // 2
        g = 5 * scale // 3
        draw.line((cx - g, cy, cx + g, cy), fill=(0, 0, 0), width=3)
        draw.line((cx, cy - g, cx, cy + g), fill=(0, 0, 0), width=3)
        draw.line((cx - g, cy, cx + g, cy), fill=(255, 255, 255), width=1)
        draw.line((cx, cy - g, cx, cy + g), fill=(255, 255, 255), width=1)
    return img


def pictures_folder() -> Path:
    xdg = os.environ.get("XDG_PICTURES_DIR", "")
    base = Path(xdg).expanduser() if xdg else Path.home() / "Pictures"
    if not base.is_absolute():
        base = Path.home() / "Pictures"
    return base / "TC001"


def snapshot_paths(directory: Path | None = None) -> tuple[Path, Path, Path]:
    folder = directory or pictures_folder()
    stem = datetime.now().strftime("TC001_%Y%m%d_%H%M%S_%f")[:-3]
    return folder / f"{stem}.png", folder / f"{stem}.bin", folder / f"{stem}.json"


def save_snapshot(
    frame: bytes,
    temp: np.ndarray,
    png_path: Path,
    raw_path: Path | None = None,
    meta_path: Path | None = None,
    *,
    palette: str = "ironbow",
    rotate: int = 0,
    scale: int = 3,
    camera: Camera | None = None,
) -> Path:
    png_path.parent.mkdir(parents=True, exist_ok=True)
    render_thermal(temp, palette=palette, rotate=rotate, scale=scale).save(png_path)
    if raw_path is not None:
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(frame)
    if meta_path is not None:
        s = stats(temp, rotate)
        meta = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "usb": f"{USB_VID}:{USB_PID}",
            "serial": camera.serial if camera else None,
            "device": camera.device if camera else None,
            "frame_bytes": len(frame),
            "width": WIDTH,
            "height": HEIGHT,
            "formula": "celsius = raw/64 - 50.0",
            "palette": palette,
            "rotate": rotate,
            "min_c": round(s["min"], 3),
            "max_c": round(s["max"], 3),
            "center_c": round(s["center"], 3),
            "mean_c": round(s["mean"], 3),
        }
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(meta, indent=2) + "\n")
    return png_path


def _print_summary(temp: np.ndarray, rotate: int = 0) -> None:
    s = stats(temp, rotate)
    print(
        f"min {s['min']:.2f} °C   center {s['center']:.2f} °C   "
        f"max {s['max']:.2f} °C   mean {s['mean']:.2f} °C"
    )


def cmd_check(args: argparse.Namespace) -> int:
    cam = resolve_camera(args.device)
    print(f"camera: USB {USB_VID}:{USB_PID}  serial {cam.serial}  node {cam.device}")
    frames = read_frames(cam.device, count=3)
    decoded = [t for f in frames if (t := decode_frame(f)) is not None]
    if not decoded:
        raise CameraError(
            "frames arrived but none matched the 4x12305 temperature format; "
            "the camera may be a different TC001 variant or busy"
        )
    temp = decoded[-1]
    print(
        f"mode: YUYV {V4L2_WIDTH}x{V4L2_HEIGHT}, frame {FRAME_SIZE} bytes, "
        f"header magic 0x{MAGIC:08x}, marker 0x{MARKER:08x}"
    )
    _print_summary(temp)
    print("ok: temperature stream decoded")
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    cam = resolve_camera(args.device)
    frames = read_frames(cam.device, count=2)
    good = [(f, t) for f in frames if (t := decode_frame(f)) is not None]
    if not good:
        raise CameraError("no decodable 256x192 temperature frame received")
    frame, temp = good[-1]
    if args.output:
        png_path = Path(args.output).expanduser()
        raw_path = Path(args.raw).expanduser() if args.raw else None
        meta_path = Path(str(png_path.with_suffix("")) + ".json") if args.raw else None
    else:
        png_path, raw_path, meta_path = snapshot_paths()
    save_snapshot(
        frame,
        temp,
        png_path,
        raw_path,
        meta_path,
        palette=args.palette,
        rotate=args.rotate,
        scale=args.scale,
        camera=cam,
    )
    _print_summary(temp, args.rotate)
    print(f"saved {png_path}")
    if raw_path:
        print(f"saved {raw_path}")
    return 0


def cmd_view(args: argparse.Namespace) -> int:
    try:
        import tkinter as tk
        from PIL import ImageTk
    except Exception as exc:  # pragma: no cover - depends on GUI environment
        raise CameraError(f"GUI support is unavailable ({exc}); use `tc001 snapshot`") from exc

    try:
        root = tk.Tk()
    except Exception as exc:
        raise CameraError(
            f"cannot open a window ({exc}); run inside the desktop session or use `tc001 snapshot`"
        ) from exc

    app = _ViewerApp(root, tk, ImageTk, args)

    def stop_viewer(*_args) -> None:
        app.stop.set()  # picked up by _tick; Tk is only touched from the Tk thread

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop_viewer)
    try:
        root.mainloop()
    finally:
        app.close()
    return 0


class _ViewerApp:
    def __init__(self, root, tk, image_tk, args: argparse.Namespace) -> None:
        self.root = root
        self.tk = tk
        self.image_tk = image_tk
        self.device_arg = args.device
        self.palette_names = list(_PALETTE_NAMES)
        self.palette_index = self.palette_names.index(args.palette)
        self.rotate = args.rotate
        self.scale = args.scale
        self.stop = threading.Event()
        self.closed = False
        self.lock = threading.Lock()
        self.latest: tuple[bytes, np.ndarray, float] | None = None
        self.seq = 0
        self.fps = 0.0
        self.status = "starting camera…"
        self.flash_text = ""
        self.flash_until = 0.0
        self.last_seq = -1
        self.proc: subprocess.Popen | None = None
        self.photo = None

        root.title("TOPDON TC001 — Thermal")
        root.configure(bg="#12141a")
        root.resizable(False, False)

        bar = tk.Frame(root, bg="#12141a")
        bar.pack(fill="x", padx=14, pady=(12, 6))
        self.min_label = self._readout(bar, "#7fd4ff", "Min")
        self.center_label = self._readout(bar, "#ffffff", "Center")
        self.max_label = self._readout(bar, "#ff7b7b", "Max")

        self.image_label = tk.Label(root, bg="#000000", bd=0)
        self.image_label.pack(padx=14)

        controls = tk.Frame(root, bg="#12141a")
        controls.pack(fill="x", padx=14, pady=10)
        self._button(controls, "Snapshot (S)", self.take_snapshot)
        self._button(controls, "Palette (P)", self.cycle_palette)
        self._button(controls, "Rotate (R)", self.rotate_next)
        self._button(controls, "Quit (Q)", self.close)

        self.status_label = tk.Label(
            root, text="", bg="#12141a", fg="#aab2c5", anchor="w",
            font=("DejaVu Sans", 10),
        )
        self.status_label.pack(fill="x", padx=14, pady=(0, 12))

        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<KeyPress>", self._on_key)
        root.focus_set()

        self.thread = threading.Thread(target=self._reader, name="tc001-reader", daemon=True)
        self.thread.start()
        self.root.after(33, self._tick)

    def _readout(self, parent, colour: str, name: str):
        frame = self.tk.Frame(parent, bg="#12141a")
        frame.pack(side="left", expand=True, fill="x")
        self.tk.Label(
            frame, text=name.upper(), bg="#12141a", fg="#8b93a7",
            font=("DejaVu Sans", 9, "bold"),
        ).pack()
        value = self.tk.Label(
            frame, text="—", bg="#12141a", fg=colour,
            font=("DejaVu Sans", 20, "bold"),
        )
        value.pack()
        return value

    def _button(self, parent, text: str, command) -> None:
        self.tk.Button(
            parent, text=text, command=command, bg="#242938", fg="#f2f4f8",
            activebackground="#343b50", activeforeground="#ffffff",
            relief="flat", bd=0, padx=12, pady=6, font=("DejaVu Sans", 10),
            highlightthickness=0,
        ).pack(side="left", padx=(0, 8))

    def _on_key(self, event) -> None:
        key = event.char.lower() if event.char else ""
        if key == "s":
            self.take_snapshot()
        elif key == "p":
            self.cycle_palette()
        elif key == "r":
            self.rotate_next()
        elif key == "q":
            self.close()

    def _set_status(self, text: str) -> None:
        with self.lock:
            self.status = text

    def _reader(self) -> None:
        device_arg = self.device_arg
        last_frame_time: float | None = None
        while not self.stop.is_set():
            try:
                cam = resolve_camera(device_arg)
                self._set_status(f"streaming · {cam.device}" + (f" · serial {cam.serial}" if cam.serial != "unknown" else ""))
                proc = subprocess.Popen(
                    capture_command(cam.device),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                self.proc = proc
                assert proc.stdout is not None
                for frame in FrameReader(proc.stdout).frames():
                    temp = decode_frame(frame)
                    if temp is None or self.stop.is_set():
                        continue
                    now = time.monotonic()
                    if last_frame_time is not None and now > last_frame_time:
                        inst = 1.0 / (now - last_frame_time)
                        if inst < 100:  # ignore reconnect gaps
                            self.fps = inst if self.fps == 0 else 0.9 * self.fps + 0.1 * inst
                    last_frame_time = now
                    with self.lock:
                        self.latest = (frame, temp, time.time())
                        self.seq += 1
            except (CameraError, OSError):
                pass
            finally:
                if self.proc is not None:
                    _terminate(self.proc)
                    self.proc = None
            if not self.stop.is_set():
                self._set_status("camera disconnected — waiting for 2bdf:0102 …")
                self.stop.wait(0.7)

    def _tick(self) -> None:
        if self.stop.is_set():
            self.close()
            return
        with self.lock:
            seq, latest, status, fps = self.seq, self.latest, self.status, self.fps
        if latest is not None and seq != self.last_seq:
            self.last_seq = seq
            frame, temp, _ = latest
            self.show_frame(frame, temp)
            s = stats(temp, self.rotate)
            self.min_label.config(text=f"{s['min']:.1f} °C")
            self.center_label.config(text=f"{s['center']:.1f} °C")
            self.max_label.config(text=f"{s['max']:.1f} °C")
        if time.monotonic() < self.flash_until:
            text = self.flash_text
        else:
            text = f"{status} · {fps:.0f} fps · {self.palette_names[self.palette_index]} · {self.rotate}°"
        self.status_label.config(text=text)
        self.root.after(33, self._tick)

    def show_frame(self, frame: bytes, temp: np.ndarray) -> None:
        img = render_thermal(
            temp, self.palette_names[self.palette_index], self.rotate, self.scale
        )
        self.photo = self.image_tk.PhotoImage(img)
        self.image_label.config(image=self.photo)

    def cycle_palette(self) -> None:
        self.palette_index = (self.palette_index + 1) % len(self.palette_names)
        self.last_seq = -1

    def rotate_next(self) -> None:
        self.rotate = (self.rotate + 90) % 360
        self.last_seq = -1

    def take_snapshot(self) -> None:
        with self.lock:
            latest = self.latest
        if latest is None:
            self._flash_status("no frame yet — snapshot skipped")
            return
        frame, temp, _ = latest
        png_path, raw_path, meta_path = snapshot_paths()
        try:
            cam = resolve_camera(self.device_arg)
            save_snapshot(
                frame, temp, png_path, raw_path, meta_path,
                palette=self.palette_names[self.palette_index],
                rotate=self.rotate, scale=self.scale, camera=cam,
            )
        except Exception as exc:
            self._flash_status(f"snapshot failed: {exc}")
            return
        self._flash_status(f"saved {png_path}")

    def _flash_status(self, text: str) -> None:
        self.flash_text = text
        self.flash_until = time.monotonic() + 3.0
        self.status_label.config(text=text)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.stop.set()
        if self.proc is not None:
            _terminate(self.proc)
        try:
            self.root.destroy()
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tc001",
        description=(
            "TOPDON TC001 (USB 2bdf:0102) thermal camera tools. "
            "Read-only: standard UVC streaming only; no vendor commands."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="find the camera and verify the temperature stream")
    check.add_argument("--device", help="override video node, e.g. /dev/video2")
    check.set_defaults(func=cmd_check)

    snapshot = sub.add_parser("snapshot", help="save one false-colour PNG (and optionally raw frame)")
    snapshot.add_argument("output", nargs="?", help="output PNG (default: ~/Pictures/TC001/TC001_<time>.png)")
    snapshot.add_argument("--device", help="override video node, e.g. /dev/video2")
    snapshot.add_argument("--palette", choices=_PALETTE_NAMES, default="ironbow")
    snapshot.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    snapshot.add_argument("--scale", type=int, default=3, help="pixel scale factor (default 3)")
    snapshot.add_argument("--raw", metavar="PATH", help="also save the untouched 98,440-byte camera frame")
    snapshot.set_defaults(func=cmd_snapshot)

    view = sub.add_parser("view", help="open the live thermal viewer")
    view.add_argument("--device", help="override video node, e.g. /dev/video2")
    view.add_argument("--palette", choices=_PALETTE_NAMES, default="ironbow")
    view.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0)
    view.add_argument("--scale", type=int, default=3, help="pixel scale factor (default 3)")
    view.set_defaults(func=cmd_view)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CameraError as exc:
        print(f"tc001: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
