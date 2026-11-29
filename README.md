# webcam-hand-mouse

Use the laptop webcam as a mouse.

MediaPipe finds the hand landmarks and I drive the real Windows cursor from them.
The palm center moves the pointer in relative mode, so it feels 1:1 instead of
fighting the system's pointer acceleration. Pinches click, and a couple of
latched modes handle scrolling and "lifting" the mouse. It runs on the CPU on an
ordinary laptop. I use this as my actual mouse, not a demo.

## How it works

Movement takes the average of the four palm knuckle points and shifts the cursor
by the frame-to-frame delta, times a gain. Using the palm instead of a fingertip
means a pinch doesn't yank the cursor around. One-Euro smoothing pulls out the
webcam jitter without much lag.

Every gesture is a thumb-to-finger pinch, with separate press and release
thresholds so it doesn't flicker:

| pinch | does |
| --- | --- |
| thumb + index | left click (hold to drag) |
| thumb + middle | right click |
| thumb + ring | toggle scroll lock |
| thumb + pinky | toggle lift |

**Scroll** is latched and carries momentum. One swipe sets a direction and speed,
and it keeps rolling after your hand stops. Swipe the other way to reverse it, or
pinch ring/click to quit the mode.

**Lift** freezes the cursor while you move your hand back to a comfortable spot,
then you pinch it again to carry on. Same idea as picking a real mouse off the pad
and setting it back down. The baseline resets on resume, so the pointer doesn't
jump.

**Threads.** The camera, detection, input, and overlay run on a worker thread; the
main thread only draws the preview. That way dragging the preview window can't
freeze the mouse itself. The preview picture does pause for the moment you hold a
drag (a Windows quirk), so if you just want it out of the way, press F7 to hide it.

## Running it

Windows, Python 3.11, and a webcam. MediaPipe doesn't ship 3.13 wheels yet, so 3.11
is the safe pick.

Double-click `run.bat`. It creates the venv, installs deps, and starts. Or by hand:

```
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe hand_mouse.py
```

The model (`hand_landmarker.task`, about 8 MB) is checked in, so there's nothing
else to download.

Keys: F7 hide/show the preview, F8 toggle active/idle, F9 quit. Closing the
preview with its X also quits. Only one copy runs at a time.

## Tuning

It's all in the Tunables block at the top of `hand_mouse.py`. `BASE_GAIN` is
sensitivity (I ended up at 5.0), plus the One-Euro cutoffs and the pinch
thresholds. The preview shows live ratio bars for each gesture; watch those while
you tighten a threshold to fit your hand.

## Caveats

- Windows only. It pokes `SetCursorPos` and `SendInput` directly.
- MediaPipe needs Python 3.12 or older.
- Hobby tool. It works for me, but don't drive anything safety-critical with it.

## License

MIT. See [LICENSE](LICENSE).
