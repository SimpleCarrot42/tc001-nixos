# tc001-nixos

[![CI](https://github.com/SimpleCarrot42/tc001-nixos/actions/workflows/ci.yml/badge.svg)](https://github.com/SimpleCarrot42/tc001-nixos/actions/workflows/ci.yml)

Live viewer, snapshots and a health check for the **TOPDON TC001 with USB ID `2bdf:0102`** (Hik/TM32-based TC001N-class hardware) on NixOS and other Linux systems.

![tc001 live viewer](docs/screenshot.png)

It talks to the camera **only through the stock `uvcvideo` driver and `v4l2-ctl`**: standard UVC streaming and format selection. It sends **no vendor control commands**, does not touch calibration, flash, FFC/shutter or persistent camera settings, and needs no kernel patch, udev quirk or vendor SDK.

## Commands

```sh
tc001 check       # find the camera, decode frames, print temperatures
tc001 view        # live window with readouts, palette and rotation controls
tc001 snapshot    # save a false-colour PNG (+ optional raw frame and metadata)
```

### Viewer

| Control | Action |
|---|---|
| `S` / **Snapshot** | Save `TC001_<time>.png`, raw 98,440-byte `.bin`, and `.json` metadata |
| `P` / **Palette** | Cycle ironbow → white-hot → black-hot |
| `R` / **Rotate** | Rotate 90° |
| `Q` / **Quit** | Close the viewer |

The window shows true minimum / centre / maximum temperatures. Colour auto-contrast uses the 1st–99th percentile so a single hot pixel does not wash out the scene; the numeric readouts still use the real min/max. If the camera is unplugged, the viewer waits and resumes when it reappears. Only one program can stream the camera at a time — close other viewers or browser tabs if opening fails.

Snapshots go to `$XDG_PICTURES_DIR/TC001` (default `~/Pictures/TC001`).

### Snapshot from the command line

```sh
tc001 snapshot
tc001 snapshot board.png --palette white-hot --rotate 90 --raw board.bin
```

Options: `--palette ironbow|white-hot|black-hot`, `--rotate 0|90|180|270`, `--scale N` (default 3 → 768×576 PNG), `--raw PATH` (also saves the untouched 98,440-byte frame plus a `.json` metadata file), `--device /dev/videoN` (override auto-detection).

`tc001 check` exits non-zero with a clear message if the camera is missing, the device is busy, or the stream cannot be decoded.

## Compatibility

Verified on:

- NixOS 26.11, kernel 7.2.4, stock `uvcvideo`, no `modprobe` quirks.
- TOPDON TC001 enumerating as `2bdf:0102`, manufacturer `Camera`, product `USB Camera`.
- The dedicated temperature-only mode: UVC **`YUYV 4x12305` at 25 fps**, 98,440 bytes per frame.

This is a small, single-maintainer tool tested on one camera unit. Other `2bdf:0102` devices may use different stream layouts: for example the TC001 Mini uses `4x2321` raw-data frames, and older TC001 revisions use `0bda:5830` or `3474:4321`. Those are **not supported** by this repo. If the camera is found but the stream does not decode, `tc001 check` reports that instead of showing invented temperatures.

The temperature output is the camera's own uncalibrated radiometric result (manufacturer accuracy class: ±2 °C or 2 %), not a traceable black-body measurement and not suitable for medical, fire-safety or certification use. The camera's automatic shutter/FFC continues to operate; this tool does not trigger it.

## Installation

### Try or run from a clone

```sh
git clone https://github.com/SimpleCarrot42/tc001-nixos.git
cd tc001-nixos
nix run .# -- check
nix run .# -- view
```

### Install in your user profile

```sh
nix profile add .
tc001 check
```

This also adds the “TC001 Thermal Camera” launcher to your desktop environment. Remove it with `nix profile remove <name-or-index>` (see `nix profile list`).

### NixOS module

The flake exposes `nixosModules.default`. It installs `tc001` system-wide and can add existing users to the `video` group, which is useful for SSH/headless sessions where logind's active-seat ACL does not apply.

Add the flake input to `/etc/nixos/flake.nix`:

```nix
inputs.tc001 = {
  url = "github:SimpleCarrot42/tc001-nixos";
  inputs.nixpkgs.follows = "nixpkgs";
};
```

Create `/etc/nixos/tc001.nix`:

```nix
{ inputs, ... }:
{
  imports = [ inputs.tc001.nixosModules.default ];

  programs.tc001.enable = true;
  programs.tc001.users = [ "alice" ];
}
```

Add `./tc001.nix` to the `imports` list in `/etc/nixos/configuration.nix`, then rebuild:

```sh
sudo nixos-rebuild switch --flake /etc/nixos#<your-host>
```

Log out and back in after the first switch so the new `video` group membership takes effect. The camera itself needs no boot option, kernel parameter or udev rule: it already binds to `uvcvideo`.

#### Helper script for a standard `/etc/nixos` flake

`nixos/apply.sh` automates the steps above for a flake-based `/etc/nixos` setup:

```sh
./nixos/apply.sh
# or: TC001_USER=alice FLAKE_ATTR=my-host ./nixos/apply.sh
```

It self-elevates with `sudo`, auto-detects the single `nixosConfigurations` attribute (or uses `FLAKE_ATTR`), backs up `flake.nix`, `flake.lock`, `configuration.nix` and any existing `tc001.nix` to `/etc/nixos/tc001-backup-<timestamp>/`, adds the `tc001` input and `./tc001.nix` import, generates `/etc/nixos/tc001.nix` for `TC001_USER`/`SUDO_USER`, validates the flake evaluation (restoring the backups on failure), and runs `nixos-rebuild switch`. It is a convenience for the common single-flake setup, not a general NixOS deployment tool; the manual module steps above always work.

## How it works

The camera advertises several unusual UVC modes. This tool selects the temperature-only one, **`YUYV 4x12305` at 25 fps**. Each buffer is exactly **98,440 bytes**:

```
offset 0    4 bytes   magic   0x70827773 (LE)
offset 4    4 bytes   132     (header length after the magic)
offset 132  4 bytes   marker  0xAABBCCDD (LE)
offset 136  98,304 B  256 x 192 little-endian uint16 temperature samples
```

Temperature conversion, in °C:

```
T = raw / 64.0 - 50.0
```

The same camera also advertises `256x392`, which is what many older TC001 guides assume. **Do not use it for temperature on this unit:** its top band is not on the same scale as the temperature plane (on the test unit the same scene read ~31 °C in the `256x392` top band and ~21 °C in the dedicated temperature mode, while the camera's own mode-8 header statistics agreed with ~21 °C). The repo deliberately selects the temperature-only mode instead.

## Troubleshooting

```sh
lsusb | grep -i 2bdf          # expect: 2bdf:0102 ... USB Camera
ls -l /dev/video*             # capture node is auto-detected via sysfs, not hard-coded
tc001 check                   # decodes frames and prints min/center/max
```

- **`Permission denied`** — run from the local desktop session (logind grants an ACL on `/dev/video*`), or add your user to `video` (`programs.tc001.users = [ "alice" ];`) and log in again.
- **`Device or resource busy`** — another process is streaming the camera. Close it; the tool never kills other applications. If a previous viewer was force-killed and `v4l2-ctl` is still running, stop that process too.
- **Not found** — check the cable/port; try another USB port. The camera must settle as `2bdf:0102` (not `2bdf:0106`).
- **Do not** copy the widely posted `options uvcvideo quirks=0x02` workaround: it is global for all UVC devices and was not needed here. No vendor command or firmware tool is required, and none should be run just to make streaming work.

## Development

```sh
nix develop -c python -m unittest discover -s tests -v
nix flake check
nix build .#default
```

The unit tests use synthetic frames and do not need the camera. `tc001 check` is the live hardware test. CI runs `nix flake check` and `nix build .#default`.

Layout:

```
src/tc001.py       frame reader, decoder, renderer, CLI and Tk viewer
tests/             unit tests (decode, resync, render, snapshot, CLI)
package.nix        Nix package (Python + numpy + Pillow + tkinter + v4l-utils)
module.nix         NixOS module (package + optional video group membership)
flake.nix          flake outputs: package, app, checks, devShell, NixOS module
nixos/apply.sh     optional generic helper for /etc/nixos flake setups
desktop/           .desktop launcher and icon
docs/              README screenshot
.github/workflows/ CI
```

## Design notes and limits

- **Read-only safety:** only `v4l2-ctl --set-fmt-video=... --stream-mmap --stream-to=-` is run. No `--set-ctrl`, no USB control transfers, no `ioctl` other than standard V4L2 format/stream setup by `v4l2-ctl`.
- **Frame sync:** the reader validates magic, marker and frame length, and resynchronises on the next valid header if a short/corrupt buffer arrives. `v4l2-ctl` supplies whole frames in normal operation.
- **Not implemented (deliberately small):** video recording, hardware emissivity/ambient/distance changes, FFC/shutter button, multi-camera side-by-side, older TC001 variants or the TC001 Mini. Raw frames are saved on snapshot, so offline analysis can be added later from `.bin` + the documented formula.
- **Attribution:** the format was established by public reverse-engineering of this camera family, notably [3ricj/IRPanoView](https://github.com/3ricj/IRPanoView), [manbehindthemadness/based-thermals](https://github.com/manbehindthemadness/based-thermals), [babs/tc001-mini-linux](https://github.com/babs/tc001-mini-linux) and [Scottapotamas/ht-203u-sandbox](https://github.com/Scottapotamas/ht-203u-sandbox). This repo is an independent, read-only NixOS-focused implementation; it contains no code copied from those projects.

## License

MIT — see `LICENSE`.
