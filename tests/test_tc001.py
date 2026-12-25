import io
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import tc001  # noqa: E402


def make_frame(raw: np.ndarray) -> bytes:
    header = bytearray(tc001.HEADER_SIZE)
    struct.pack_into("<I", header, 0, tc001.MAGIC)
    struct.pack_into("<I", header, 4, 132)
    struct.pack_into("<I", header, 132, tc001.MARKER)
    return bytes(header) + raw.astype("<u2").tobytes()


def raw_for_celsius(celsius: float) -> int:
    return round((celsius + tc001.TEMP_OFFSET) * tc001.TEMP_SCALE)


class DecodeTests(unittest.TestCase):
    def test_decode_known_temperatures(self):
        raw = np.zeros((tc001.HEIGHT, tc001.WIDTH), dtype="<u2")
        raw[:] = raw_for_celsius(25.0)
        raw[0, 0] = raw_for_celsius(0.0)
        raw[1, 1] = raw_for_celsius(100.0)
        temp = tc001.decode_frame(make_frame(raw))
        self.assertIsNotNone(temp)
        self.assertEqual(temp.shape, (192, 256))
        self.assertAlmostEqual(float(temp[10, 10]), 25.0, places=3)
        self.assertAlmostEqual(float(temp[0, 0]), 0.0, places=3)
        self.assertAlmostEqual(float(temp[1, 1]), 100.0, places=3)

    def test_rejects_bad_size_magic_and_marker(self):
        raw = np.full((tc001.HEIGHT, tc001.WIDTH), raw_for_celsius(25.0), dtype="<u2")
        good = make_frame(raw)
        self.assertIsNone(tc001.decode_frame(good[:-1]))
        self.assertIsNone(tc001.decode_frame(good + b"\x00"))
        bad_magic = bytearray(good)
        bad_magic[0] ^= 0xFF
        self.assertIsNone(tc001.decode_frame(bytes(bad_magic)))
        bad_marker = bytearray(good)
        bad_marker[132] ^= 0xFF
        self.assertIsNone(tc001.decode_frame(bytes(bad_marker)))

    def test_stats_and_rotation(self):
        temp = np.arange(tc001.HEIGHT * tc001.WIDTH, dtype=np.float32).reshape(
            tc001.HEIGHT, tc001.WIDTH
        )
        s = tc001.stats(temp, 0)
        self.assertEqual(s["min"], 0.0)
        self.assertEqual(s["max"], float(temp.size - 1))
        self.assertEqual(s["center"], float(temp[96, 128]))
        rotated = np.rot90(temp, 1)
        self.assertEqual(
            tc001.stats(temp, 90)["center"],
            float(rotated[rotated.shape[0] // 2, rotated.shape[1] // 2]),
        )


class FrameReaderTests(unittest.TestCase):
    def setUp(self):
        raw = np.full((tc001.HEIGHT, tc001.WIDTH), raw_for_celsius(25.0), dtype="<u2")
        self.frame = make_frame(raw)
        self.assertIsNotNone(tc001.decode_frame(self.frame))

    def test_clean_stream(self):
        stream = io.BytesIO(self.frame * 3)
        got = list(tc001.FrameReader(stream).frames())
        self.assertEqual(got, [self.frame] * 3)

    def test_short_reads(self):
        class ShortStream(io.BytesIO):
            def read(self, size=-1):
                return super().read(min(size, 777))

        got = list(tc001.FrameReader(ShortStream(self.frame * 2)).frames())
        self.assertEqual(got, [self.frame] * 2)

    def test_garbage_prefix_and_corrupt_frame_resync(self):
        corrupt = bytearray(self.frame)
        corrupt[132] ^= 0xFF  # marker broken; must not be yielded
        stream = io.BytesIO(b"junk" + self.frame + bytes(corrupt) + self.frame)
        got = list(tc001.FrameReader(stream).frames())
        self.assertEqual(got, [self.frame, self.frame])

    def test_ignores_magic_inside_payload(self):
        raw = np.full((tc001.HEIGHT, tc001.WIDTH), raw_for_celsius(25.0), dtype="<u2")
        frame = bytearray(make_frame(raw))
        frame[tc001.HEADER_SIZE : tc001.HEADER_SIZE + 4] = struct.pack("<I", tc001.MAGIC)
        stream = io.BytesIO(b"\x00" + bytes(frame))
        got = list(tc001.FrameReader(stream).frames())
        self.assertEqual(got, [bytes(frame)])


class RenderTests(unittest.TestCase):
    def setUp(self):
        raw = np.zeros((tc001.HEIGHT, tc001.WIDTH), dtype="<u2")
        raw[:] = raw_for_celsius(20.0)
        raw[10, 20] = raw_for_celsius(80.0)
        raw[30, 40] = raw_for_celsius(-10.0)
        self.temp = tc001.decode_frame(make_frame(raw))

    def test_palettes_and_size(self):
        for name in tc001._PALETTE_NAMES:
            lut = tc001.palette_lut(name)
            self.assertEqual(lut.shape, (256, 3))
            img = tc001.render_thermal(self.temp, palette=name, scale=2)
            self.assertEqual(img.size, (512, 384))
            self.assertEqual(img.mode, "RGB")

    def test_rotation_changes_aspect(self):
        img = tc001.render_thermal(self.temp, rotate=90, scale=2)
        self.assertEqual(img.size, (384, 512))

    def test_snapshot_files(self):
        frame = make_frame(np.zeros((192, 256), dtype="<u2"))
        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "shot.png"
            raw = Path(td) / "shot.bin"
            meta = Path(td) / "shot.json"
            tc001.save_snapshot(
                frame, self.temp, png, raw, meta, rotate=90, scale=2,
                camera=tc001.Camera("/dev/video2", "SERIAL", "/sys/fake"),
            )
            self.assertEqual(raw.read_bytes(), frame)
            with Image.open(png) as img:
                self.assertEqual(img.size, (384, 512))
            data = json.loads(meta.read_text())
            self.assertEqual(data["serial"], "SERIAL")
            self.assertEqual(data["formula"], "celsius = raw/64 - 50.0")
            self.assertAlmostEqual(data["max_c"], 80.0, places=2)

    def test_snapshot_paths_use_xdg_pictures_dir(self):
        with mock.patch.dict(os.environ, {"XDG_PICTURES_DIR": "/tmp/pics"}, clear=False):
            png, raw, meta = tc001.snapshot_paths()
        self.assertEqual(png.parent, Path("/tmp/pics/TC001"))
        self.assertEqual(raw.parent, png.parent)
        self.assertEqual(meta.parent, png.parent)
        self.assertEqual(png.suffix, ".png")
        self.assertEqual(raw.suffix, ".bin")
        self.assertEqual(meta.suffix, ".json")


class CliTests(unittest.TestCase):
    def test_parser(self):
        parser = tc001.build_parser()
        args = parser.parse_args(["snapshot", "out.png", "--palette", "white-hot", "--rotate", "90"])
        self.assertEqual(args.command, "snapshot")
        self.assertEqual(args.output, "out.png")
        self.assertEqual(args.palette, "white-hot")
        self.assertEqual(args.rotate, 90)

    def test_unknown_palette_rejected(self):
        parser = tc001.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["view", "--palette", "nope"])


if __name__ == "__main__":
    unittest.main()
