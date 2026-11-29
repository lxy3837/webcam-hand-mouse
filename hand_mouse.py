"""
Hand-tracking virtual mouse (webcam -> relative cursor, pinch-to-click, scroll, clutch).

Design:
  - Cursor movement uses SetCursorPos (absolute), NOT relative MOUSEEVENTF_MOVE,
    so the OS pointer-acceleration curve is bypassed -> 1:1 direct feel.
  - Movement anchor = palm center (mean of MCP joints 5/9/13/17), which stays
    still during a pinch, so clicking/dragging does not drag the cursor around.
  - Gestures (all thumb-<finger> pinches, hysteresis to kill chatter):
      thumb-index  = LEFT click   (quick = click, hold = drag)
      thumb-middle = RIGHT click
      thumb-ring   = SCROLL LOCK  (toggle latch + momentum, see below)
      thumb-pinky  = LIFT / clutch (toggle latch; move hand without moving cursor)
  - Scroll is momentum-style: a swipe sets a scroll RATE in that direction which
    PERSISTS when the hand stops and only flips when the hand reverses.
  - One-Euro filter on the anchor removes jitter with low latency.

Threading:
  - A WORKER thread owns the camera + MediaPipe + input injection + overlay drawing.
    The MAIN thread only displays the latest annotated frame (cv2.imshow/waitKey).
  - Why: dragging a Win32 window triggers a modal move loop that blocks the thread
    that owns that window. With the split, dragging/moving the preview never stalls
    the hand mouse itself - only the preview picture pauses while you hold the drag.

Controls:
  F7  hide / show the preview window (tuck it away without dragging)
  F8  toggle ACTIVE / IDLE  (only injects input while ACTIVE)
  F9  quit (also 'q' when the preview is focused, or Ctrl+C)
"""

import ctypes
import math
import threading
import time
import os
import sys
from ctypes import wintypes
from types import SimpleNamespace

import numpy as np
import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision

# --------------------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(HERE, "hand_landmarker.task")

CAMERA_ID = 0
CAM_W, CAM_H = 640, 480
MIRROR = True                      # mirror frame so moving hand right moves cursor right

# Movement
BASE_GAIN = 5.0                    # sensitivity: screen px per camera px
ACCEL = 0.9                        # extra gain proportional to speed (0 = off)
ACCEL_REF = 60.0                   # px/frame considered "fast" for acceleration
DEADZONE = 1.2                     # camera px; ignore sub-jitter

# One-Euro filter (lower min_cutoff = smoother, higher beta = less lag on fast moves)
OE_MIN_CUTOFF = 1.0
OE_BETA = 0.8
OE_D_CUTOFF = 1.0

# Pinch hysteresis (ratio = pinch_dist / hand_scale)
LEFT_ON, LEFT_OFF = 0.35, 0.52
RIGHT_ON, RIGHT_OFF = 0.32, 0.50
RING_ON, RING_OFF = 0.32, 0.50      # thumb-ring pinch = scroll lock toggle
PINKY_ON, PINKY_OFF = 0.42, 0.58    # thumb-pinky pinch = "lift mouse" (clutch) toggle

# Scroll is momentum-style: a swipe sets a scroll RATE in its direction that
# PERSISTS when the hand stops (keeps scrolling), and only flips when the hand
# reverses. Exit the lock (ring pinch / click) to stop.
SCROLL_PX_PER_TICK = 20             # hand speed (px/s) that maps to 1 wheel tick/s
SCROLL_MOVE_DEADZONE = 2.0          # per-frame px; below this the hand counts as "still" (keep rate)
SCROLL_MAX_TPS = 18                 # max ticks per second (caps hard swipes)
SCROLL_MAX_TICKS_PER_FRAME = 4      # cap ticks emitted per frame (frame-drop safety)

DEFAULT_ACTIVE = True              # start controlling immediately
HOTKEY_PREVIEW = 0x76              # VK_F7  hide/show preview
HOTKEY_TOGGLE = 0x77               # VK_F8  ACTIVE/IDLE
HOTKEY_QUIT = 0x78                 # VK_F9  quit

# --------------------------------------------------------------------------------------
# Win32: mouse injection + key polling
# --------------------------------------------------------------------------------------
user32 = ctypes.windll.user32
try:
    user32.SetProcessDPIAware()
except Exception:
    pass

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("ii", _INPUTunion)]


INPUT_MOUSE = 0
ME_MOVE = 0x0001
ME_LEFTDOWN = 0x0002
ME_LEFTUP = 0x0004
ME_RIGHTDOWN = 0x0008
ME_RIGHTUP = 0x0010
ME_WHEEL = 0x0800

user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int


def _send(flag, dx=0, dy=0, data=0):
    inp = INPUT(type=INPUT_MOUSE, ii=_INPUTunion(
        mi=MOUSEINPUT(dx, dy, data, flag, 0, 0)))
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def wheel(ticks):
    _send(ME_WHEEL, data=int(120 * ticks))


def get_cursor():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def set_cursor(x, y):
    user32.SetCursorPos(int(x), int(y))


def key_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


SCREEN_W = user32.GetSystemMetrics(0)
SCREEN_H = user32.GetSystemMetrics(1)

# --------------------------------------------------------------------------------------
# One-Euro filter
# --------------------------------------------------------------------------------------
class _LowPass:
    def __init__(self):
        self.y = None

    def __call__(self, x, alpha):
        self.y = x if self.y is None else alpha * x + (1.0 - alpha) * self.y
        return self.y


class OneEuro:
    def __init__(self, min_cutoff, beta, d_cutoff):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self._xf = _LowPass()
        self._df = _LowPass()
        self._last = None

    @staticmethod
    def _alpha(cutoff, dt):
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def reset(self):
        self._xf = _LowPass()
        self._df = _LowPass()
        self._last = None

    def __call__(self, x, dt):
        dt = max(dt, 1e-3)
        if self._last is None:
            self._last = x
            return self._xf(x, 1.0)
        dx = (x - self._last) / dt
        self._last = x
        edx = self._df(dx, self._alpha(self.d_cutoff, dt))
        cutoff = self.min_cutoff + self.beta * abs(edx)
        return self._xf(x, self._alpha(cutoff, dt))


# --------------------------------------------------------------------------------------
# Cursor mover with sub-pixel accumulation + external-move resync
# --------------------------------------------------------------------------------------
class Cursor:
    def __init__(self):
        self.fx, self.fy = map(float, get_cursor())
        self._last_set = (int(self.fx), int(self.fy))

    def reset(self):
        self.fx, self.fy = map(float, get_cursor())
        self._last_set = (int(self.fx), int(self.fy))

    def move(self, dx, dy):
        rx, ry = get_cursor()
        if abs(rx - self._last_set[0]) > 4 or abs(ry - self._last_set[1]) > 4:
            self.fx, self.fy = float(rx), float(ry)
        self.fx = min(max(self.fx + dx, 0.0), SCREEN_W - 1)
        self.fy = min(max(self.fy + dy, 0.0), SCREEN_H - 1)
        ix, iy = int(self.fx), int(self.fy)
        if (ix, iy) != self._last_set:
            set_cursor(ix, iy)
            self._last_set = (ix, iy)


# --------------------------------------------------------------------------------------
# Hand geometry helpers
# --------------------------------------------------------------------------------------
WRIST, THUMB, INDEX, MIDDLE, RING, PINKY = 0, 4, 8, 12, 16, 20
MCP_PALM = (5, 9, 13, 17)          # palm-center anchors
MIDDLE_MCP = 9


def lm_px(landmarks, idx, w, h):
    p = landmarks[idx]
    return p.x * w, p.y * h


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def palm_center(landmarks, w, h):
    xs = [landmarks[i].x * w for i in MCP_PALM]
    ys = [landmarks[i].y * h for i in MCP_PALM]
    return sum(xs) / len(xs), sum(ys) / len(ys)


def pinch_ratio(landmarks, finger_tip, w, h):
    scale = dist(lm_px(landmarks, WRIST, w, h), lm_px(landmarks, MIDDLE_MCP, w, h)) + 1e-6
    return dist(lm_px(landmarks, THUMB, w, h), lm_px(landmarks, finger_tip, w, h)) / scale


class Hysteresis:
    def __init__(self, on_th, off_th):
        self.on_th, self.off_th = on_th, off_th
        self.state = False

    def update(self, ratio):
        """Return 'press', 'release' or None."""
        if not self.state and ratio < self.on_th:
            self.state = True
            return "press"
        if self.state and ratio > self.off_th:
            self.state = False
            return "release"
        return None

    def force_release(self):
        was = self.state
        self.state = False
        return was


# --------------------------------------------------------------------------------------
# MediaPipe HandLandmarker
# --------------------------------------------------------------------------------------
def build_landmarker():
    opts = vision.HandLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=MODEL_PATH),
        running_mode=vision.RunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=0.5,
        min_hand_presence_confidence=0.5,
        min_tracking_confidence=0.5,
    )
    return vision.HandLandmarker.create_from_options(opts)


CONNECTIONS = [
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16),
    (13, 17), (17, 18), (18, 19), (19, 20), (0, 17),
]


def draw_overlay(frame, landmarks, active, left_ratio, right_ratio, scroll_ratio,
                 pinky_ratio, left_press, right_press, scroll_press, lift_press, fps):
    h, w = frame.shape[:2]
    if landmarks is not None:
        pts = [(int(p.x * w), int(p.y * h)) for p in landmarks]
        for a, b in CONNECTIONS:
            cv2.line(frame, pts[a], pts[b], (60, 60, 60), 1, cv2.LINE_AA)
        for i, (x, y) in enumerate(pts):
            c = (0, 220, 255) if i in (THUMB, INDEX, MIDDLE, RING, PINKY) else (180, 180, 180)
            cv2.circle(frame, (x, y), 3, c, -1, cv2.LINE_AA)
        pc = palm_center(landmarks, w, h)
        cv2.circle(frame, (int(pc[0]), int(pc[1])), 6, (0, 255, 0), 2, cv2.LINE_AA)

    # status banner
    color = (0, 200, 0) if active else (120, 120, 120)
    cv2.rectangle(frame, (0, 0), (w, 34), (30, 30, 30), -1)
    cv2.putText(frame, "ACTIVE  [F7=hide F8=toggle F9=quit]" if active
                else "IDLE  [F8=activate]",
                (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.56, color, 2, cv2.LINE_AA)
    if scroll_press:
        cv2.putText(frame, "SCROLL LOCK", (w // 2 - 55, 24),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 180, 255), 2, cv2.LINE_AA)
    if lift_press:
        cv2.putText(frame, "LIFTED", (w - 150, 24),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 120, 255), 2, cv2.LINE_AA)
    cv2.putText(frame, f"{fps:4.1f} fps", (w - 95, 24),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 200), 1, cv2.LINE_AA)

    def bar(label, ratio, on_th, off_th, pressed, y):
        cv2.putText(frame, f"{label} ratio={ratio:.2f} (on<{on_th} off>{off_th})",
                    (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (230, 230, 230), 1, cv2.LINE_AA)
        bw = 200
        bx = 8
        by = y + 6
        cv2.rectangle(frame, (bx, by), (bx + bw, by + 10), (60, 60, 60), -1)
        rx = int(bx + bw * min(max(ratio, 0.0), 1.0))
        cv2.rectangle(frame, (bx, by), (rx, by + 10),
                      (0, 200, 0) if pressed else (180, 160, 0), -1)
        if pressed:
            cv2.putText(frame, "ON", (bx + bw + 8, by + 10),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 220, 0), 1, cv2.LINE_AA)

    bar("LEFT  (thumb-index)", left_ratio, LEFT_ON, LEFT_OFF, left_press, h - 116)
    bar("RIGHT (thumb-middle)", right_ratio, RIGHT_ON, RIGHT_OFF, right_press, h - 84)
    bar("SCROLL(thumb-ring)", scroll_ratio, RING_ON, RING_OFF, scroll_press, h - 52)
    bar("LIFT  (thumb-pinky)", pinky_ratio, PINKY_ON, PINKY_OFF, lift_press, h - 20)


# --------------------------------------------------------------------------------------
# Worker thread: camera + detection + input injection + overlay drawing
# --------------------------------------------------------------------------------------
def worker_loop(state):
    cap = cv2.VideoCapture(CAMERA_ID, cv2.CAP_DSHOW)
    if not cap.isOpened():
        print("[!] Cannot open camera. Try a different CAMERA_ID.")
        state.stop.set()
        return
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAM_W)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAM_H)

    landmarker = build_landmarker()
    cursor = Cursor()
    oe_x = OneEuro(OE_MIN_CUTOFF, OE_BETA, OE_D_CUTOFF)
    oe_y = OneEuro(OE_MIN_CUTOFF, OE_BETA, OE_D_CUTOFF)
    left_btn = Hysteresis(LEFT_ON, LEFT_OFF)
    right_btn = Hysteresis(RIGHT_ON, RIGHT_OFF)
    scroll_btn = Hysteresis(RING_ON, RING_OFF)
    lift_btn = Hysteresis(PINKY_ON, PINKY_OFF)

    active = DEFAULT_ACTIVE
    left_pressed = right_pressed = False
    scroll_locked = False
    lifted = False
    scroll_accum = 0.0
    scroll_rate = 0.0
    prev_toggle = prev_quit = prev_hide = False
    last_t = time.perf_counter()
    fps = 0.0
    have_prev = False
    prev_anchor = (0.0, 0.0)
    prev_ts = None
    prev_scroll_y = 0.0
    have_scroll_prev = False

    def release_all():
        nonlocal left_pressed, right_pressed
        if left_pressed:
            _send(ME_LEFTUP)
            left_pressed = False
        if right_pressed:
            _send(ME_RIGHTUP)
            right_pressed = False
        left_btn.force_release()
        right_btn.force_release()

    try:
        while not state.stop.is_set():
            # hotkeys (edge-detected) - polled here so they work even if the
            # preview window is hidden or being dragged
            t_state = key_down(HOTKEY_TOGGLE)
            if t_state and not prev_toggle:
                active = not active
                have_prev = False
                have_scroll_prev = False
                scroll_locked = False
                lifted = False
                scroll_rate = 0.0
                oe_x.reset(); oe_y.reset(); cursor.reset()
                if not active:
                    release_all()
                print("ACTIVE" if active else "IDLE")
            prev_toggle = t_state

            h_state = key_down(HOTKEY_PREVIEW)
            if h_state and not prev_hide:
                state.show_preview = not state.show_preview
                print("preview", "ON" if state.show_preview else "OFF")
            prev_hide = h_state

            q_state = key_down(HOTKEY_QUIT)
            if q_state and not prev_quit:
                break
            prev_quit = q_state

            ok, frame = cap.read()
            if not ok:
                break
            if MIRROR:
                frame = cv2.flip(frame, 1)
            h, w = frame.shape[:2]

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            now_ms = int(time.perf_counter() * 1000)
            res = landmarker.detect_for_video(mp_img, now_ms)

            left_ratio = right_ratio = scroll_ratio = pinky_ratio = 1.0
            landmarks = res.hand_landmarks[0] if res.hand_landmarks else None

            if landmarks is not None:
                left_ratio = pinch_ratio(landmarks, INDEX, w, h)
                right_ratio = pinch_ratio(landmarks, MIDDLE, w, h)
                scroll_ratio = pinch_ratio(landmarks, RING, w, h)
                pinky_ratio = pinch_ratio(landmarks, PINKY, w, h)

                ax, ay = palm_center(landmarks, w, h)
                ax_n, ay_n = ax / w, ay / h
                if active:
                    ts = now_ms / 1000.0
                    dt = (ts - prev_ts) if prev_ts is not None else 0.033
                    prev_ts = ts

                    lev = left_btn.update(left_ratio)
                    rev = right_btn.update(right_ratio)
                    sed = scroll_btn.update(scroll_ratio)
                    lid = lift_btn.update(pinky_ratio)

                    # thumb-ring pinch toggles the scroll lock
                    if sed == "press":
                        scroll_locked = not scroll_locked
                        if scroll_locked:
                            scroll_rate = 0.0; have_scroll_prev = False; scroll_accum = 0.0
                    # thumb-pinky pinch toggles the "lift" (clutch) lock
                    if lid == "press":
                        lifted = not lifted
                        if lifted:
                            if left_pressed:
                                _send(ME_LEFTUP); left_pressed = False
                            if right_pressed:
                                _send(ME_RIGHTUP); right_pressed = False
                            have_prev = False
                    # a click pinch is an "other condition" -> leave scroll lock
                    if scroll_locked and (lev == "press" or rev == "press"):
                        scroll_locked = False

                    if scroll_locked:
                        # SCROLL MODE (latched, momentum): a swipe sets a scroll RATE in
                        # its direction; the rate PERSISTS when the hand stops and only
                        # flips when the hand reverses. Cursor frozen while locked.
                        if left_pressed:
                            _send(ME_LEFTUP); left_pressed = False
                        if right_pressed:
                            _send(ME_RIGHTUP); right_pressed = False
                        if have_scroll_prev:
                            dy = ay - prev_scroll_y
                            if abs(dy) > SCROLL_MOVE_DEADZONE:
                                v = -dy / dt                 # px/s, up = positive
                                scroll_rate = max(-SCROLL_MAX_TPS,
                                                  min(SCROLL_MAX_TPS, v / SCROLL_PX_PER_TICK))
                            scroll_accum += scroll_rate * dt
                            n = 0
                            while scroll_accum >= 1.0 and n < SCROLL_MAX_TICKS_PER_FRAME:
                                wheel(1); scroll_accum -= 1.0; n += 1
                            while scroll_accum <= -1.0 and n < SCROLL_MAX_TICKS_PER_FRAME:
                                wheel(-1); scroll_accum += 1.0; n += 1
                        prev_scroll_y = ay
                        have_scroll_prev = True
                        have_prev = False
                    elif lifted:
                        # CLUTCH: hand "lifted off the mat"; reposition without moving the
                        # cursor. Resume from the new position (baseline re-armed).
                        have_prev = False
                        have_scroll_prev = False
                        scroll_accum = 0.0
                    else:
                        have_scroll_prev = False
                        scroll_accum = 0.0
                        fx = oe_x(ax_n, dt)
                        fy = oe_y(ay_n, dt)
                        if have_prev:
                            ddx = (fx - prev_anchor[0]) * w
                            ddy = (fy - prev_anchor[1]) * h
                            spd = math.hypot(ddx, ddy)
                            if spd > DEADZONE:
                                g = BASE_GAIN * (1.0 + ACCEL * (spd / ACCEL_REF))
                                cursor.move(ddx * g, ddy * g)
                        prev_anchor = (fx, fy)
                        have_prev = True

                        if lev == "press" and not left_pressed:
                            _send(ME_LEFTDOWN); left_pressed = True
                        elif lev == "release" and left_pressed:
                            _send(ME_LEFTUP); left_pressed = False
                        if rev == "press" and not right_pressed:
                            _send(ME_RIGHTDOWN); right_pressed = True
                        elif rev == "release" and right_pressed:
                            _send(ME_RIGHTUP); right_pressed = False
            else:
                if left_pressed or right_pressed:
                    release_all()
                have_prev = False
                have_scroll_prev = False

            t_now = time.perf_counter()
            dt_real = t_now - last_t
            last_t = t_now
            if dt_real > 0:
                fps = 0.9 * fps + 0.1 * (1.0 / dt_real)

            draw_overlay(frame, landmarks, active, left_ratio, right_ratio, scroll_ratio,
                         pinky_ratio, left_pressed, right_pressed, scroll_locked, lifted, fps)
            with state.frame_lock:
                state.frame = frame
    finally:
        release_all()
        cap.release()
        try:
            landmarker.close()
        except Exception:
            pass
        state.stop.set()


# --------------------------------------------------------------------------------------
# Main thread: display only (imshow/waitKey) so window drags never stall the mouse
# --------------------------------------------------------------------------------------
def main():
    if not os.path.exists(MODEL_PATH):
        print(f"[!] Model not found: {MODEL_PATH}")
        sys.exit(1)

    # single-instance guard: a named mutex. A second launch sees ERROR_ALREADY_EXISTS
    # and exits, so you never end up with two preview windows fighting over the cursor.
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.GetLastError.restype = wintypes.DWORD
    _mutex = kernel32.CreateMutexW(None, False, "Local\\HandMouse_SingleInstance")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        print("Hand Mouse is already running. Close it first (F9, or the window's X), then relaunch.")
        sys.exit(0)

    state = SimpleNamespace(
        show_preview=True,
        stop=threading.Event(),
        frame=None,
        frame_lock=threading.Lock(),
    )

    print(f"Screen {SCREEN_W}x{SCREEN_H} | camera {CAM_W}x{CAM_H}")
    print("F7 = hide/show preview   F8 = toggle ACTIVE/IDLE   F9 (or q in preview, or Ctrl+C) = quit")
    print("Gestures: thumb-index=LEFT  thumb-middle=RIGHT  thumb-ring=SCROLL LOCK  thumb-pinky=LIFT")
    print("  scroll: swipe sets direction, keeps going until reversed or lock exits.")
    print("  lift: pinch thumb-pinky to freeze the cursor while you reposition; pinch again to resume.")
    print(f"ACTIVE at start: {DEFAULT_ACTIVE}")

    th = threading.Thread(target=worker_loop, args=(state,), daemon=True)
    th.start()

    win = "Hand Mouse"
    created = False
    topmost_prop = getattr(cv2, "WND_PROP_TOPMOST", 5)
    visible_prop = getattr(cv2, "WND_PROP_VISIBLE", 1)
    try:
        while not state.stop.is_set():
            if state.show_preview:
                if created:
                    # user clicked the window's X -> quit cleanly (cv2 would otherwise
                    # just recreate the window on the next imshow)
                    try:
                        vis = cv2.getWindowProperty(win, visible_prop)
                    except Exception:
                        vis = -1
                    if vis < 1:
                        state.stop.set()
                        break
                with state.frame_lock:
                    fr = state.frame
                if fr is not None:
                    cv2.imshow(win, fr)
                    if not created:
                        created = True
                        try:
                            cv2.setWindowProperty(win, topmost_prop, 1)
                        except Exception:
                            pass
                if (cv2.waitKey(1) & 0xFF) == ord("q"):
                    state.stop.set()
                    break
            else:
                if created:
                    try:
                        cv2.destroyWindow(win)
                    except Exception:
                        pass
                    created = False
                time.sleep(0.02)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop.set()
        th.join(timeout=3.0)
        try:
            cv2.destroyAllWindows()
        except Exception:
            pass


if __name__ == "__main__":
    main()
