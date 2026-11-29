# webcam-hand-mouse

Control the Windows cursor with your webcam — a practical, everyday hand-tracking
virtual mouse built on MediaPipe (Tasks API). Pinch to click, latch the scroll
wheel, and "lift" the mouse off the pad to reposition your hand.

> Windows only (uses Win32 `SetCursorPos` / `SendInput`). Requires Python 3.11
> (MediaPipe has no 3.13 wheels).

## Features

- **1:1 relative cursor control.** Movement uses `SetCursorPos` (absolute), which
  bypasses the OS pointer-acceleration curve, so it feels direct and predictable.
- **Palm-center anchor.** The movement anchor is the mean of the palm MCP joints,
  which stays put during a pinch — clicking and dragging don't drag the cursor.
- **One-Euro smoothing.** Removes webcam jitter with low added latency.
- **Pinch gestures with hysteresis** (separate press/release thresholds) to kill
  chatter. All four fingers are assigned:
  | Gesture | Action |
  | --- | --- |
  | thumb + index | Left click (quick = click, hold = drag) |
  | thumb + middle | Right click |
  | thumb + ring | Scroll lock (toggle; momentum) |
  | thumb + pinky | Lift / clutch (toggle; move hand without moving the cursor) |
- **Momentum scroll (latched).** A swipe sets a scroll *rate* and direction that
  keeps going when your hand stops, and only flips when you reverse. Exit the
  lock to stop. Frame-rate independent (dt-integrated).
- **Lift / clutch.** Pinch thumb-pinky to freeze the cursor while you reposition
  your hand; pinch again to resume. The relative baseline is re-armed so the
  cursor doesn't jump on release.
- **Split threads.** A worker thread owns the camera + MediaPipe + input
  injection + overlay drawing; the main thread only displays the latest frame.
  Dragging/moving the preview window never stalls the mouse itself.
- **Single-instance lock** (named mutex) so you never end up with two preview
  windows fighting over the cursor.
- Live on-screen ratio bars for each gesture, so you can eyeball/tune thresholds.

## Requirements

- Windows 10/11
- A webcam
- Python **3.11**
- Dependencies: `mediapipe`, `opencv-python`, `numpy` (see `requirements.txt`)

## Quick start (Windows)

Easiest — double-click `run.bat`. It creates a Python 3.11 venv, installs
dependencies if missing, and runs the app.

Manual:

```bat
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe hand_mouse.py
```

The `hand_landmarker.task` model (7.8 MB) is included, so it runs out of the box.

## Controls

| Key | Action |
| --- | --- |
| `F7` | Hide / show the preview window |
| `F8` | Toggle ACTIVE / IDLE (only injects input while ACTIVE) |
| `F9` | Quit (also `q` when the preview is focused, or the window's X) |

## Tuning

Open `hand_mouse.py` and edit the *Tunables* block at the top:

- `BASE_GAIN` — sensitivity (screen px per camera px). Default `5.0`.
- `ACCEL` / `ACCEL_REF` — speed-proportional acceleration.
- `OE_MIN_CUTOFF` / `OE_BETA` — One-Euro smoothing (lower cutoff = smoother,
  higher beta = less lag on fast moves).
- `LEFT_ON/OFF`, `RIGHT_ON/OFF`, `RING_ON/OFF`, `PINKY_ON/OFF` — pinch hysteresis
  thresholds. Watch the on-screen bars to pick values that fit your hand.
- `SCROLL_*` — momentum scroll speed / caps.

## Notes & limitations

- Windows-only by design (Win32 input injection).
- MediaPipe's Tasks API requires Python ≤ 3.12; use 3.11 for the smoothest wheel
  installs.
- Dragging the preview window freezes *the preview picture* only for the moment
  you hold the drag (a Win32 modal move loop); the mouse keeps working because it
  runs on a worker thread. Press `F7` to tuck the preview away instead.
- Not a medical/accessibility-certified device — just a fun, usable input toy.

## 中文速览

用笔记本摄像头当鼠标：手掌中心控制光标（相对映射，绕开系统加速），
拇指+食指/中指/无名指/小指分别对应 左键 / 右键 / 滚轮锁定 / 抬起(离合)。
滚轮是“锁定+动量”（划一下定方向，停手继续，反向才变）。`F7` 隐藏预览、
`F8` 激活/待机、`F9` 退出。仅 Windows + Python 3.11。

## License

No license file is included by default. Add one (e.g., MIT) if you intend others
to reuse the code.
