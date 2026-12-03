#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ScrcpyClient：启动 scrcpy，读取共享内存帧，通过控制桥注入命令。

控制桥使用 scrcpy 原生控制协议（大端），与 kotonebot 的 ScrcpyControlChannel
编码一致。依赖 numpy 与 OpenCV。仅 Windows 可用，因为 --frame-sink 依赖
命名共享内存（CreateFileMapping / MapViewOfFile）。
"""

from __future__ import annotations

import collections
import mmap
import socket
import struct
import subprocess
import threading
import time
import uuid
from typing import Deque, Literal, Optional

import cv2
import numpy as np

# ---- 共享内存协议：与 app/src/frame_sink_shm.c 一致 ----
MAGIC = 0x53434653  # "SCFS"
PIXFMT_I420 = 0
HEADER_FMT = "<11Iiq"
HEADER_SIZE_MIN = struct.calcsize(HEADER_FMT)  # 56
SLOT_HEADER_FMT = "<qq"
SLOT_HEADER_SIZE = struct.calcsize(SLOT_HEADER_FMT)  # 16

_HEADER_KEYS = (
    "magic",
    "version",
    "header_size",
    "width",
    "height",
    "pixfmt",
    "slot_count",
    "slot_size",
    "y_stride",
    "u_stride",
    "v_stride",
    "latest_index",
    "latest_frame_id",
)

# ---- 控制协议：scrcpy 原生控制消息（大端） ----
CONTROL_MSG_INJECT_KEYCODE = 0
CONTROL_MSG_INJECT_TEXT = 1
CONTROL_MSG_INJECT_TOUCH_EVENT = 2
CONTROL_MSG_INJECT_SCROLL_EVENT = 3
CONTROL_MSG_START_APP = 16

ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2
ACTION_HOVER_MOVE = 7

BUTTON_PRIMARY = 1
BUTTON_SECONDARY = 1 << 1
BUTTON_TERTIARY = 1 << 2

META_SHIFT_ON = 0x00000001

SCRCPY_POINTER_ID_MOUSE = (1 << 64) - 1
SCRCPY_POINTER_ID_GENERIC_FINGER = (1 << 64) - 2
SCRCPY_POINTER_ID_VIRTUAL_FINGER = (1 << 64) - 3

ANDROID_KEYCODES = {
    "home": 3,
    "back": 4,
    "tab": 61,
    "space": 62,
    "enter": 66,
    "backspace": 67,
    "pageup": 92,
    "pagedown": 93,
    "esc": 111,
    "delete": 112,
    "ctrl": 113,
    "ctrl_left": 113,
    "ctrl_right": 114,
    "shift": 59,
    "shift_left": 59,
    "shift_right": 60,
    "alt": 57,
    "alt_left": 57,
    "alt_right": 58,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "end": 123,
    "meta": 117,
    "meta_left": 117,
    "meta_right": 118,
}
ANDROID_KEYCODES.update({chr(ord("a") + i): 29 + i for i in range(26)})
ANDROID_KEYCODES.update({str(i): 7 + i for i in range(10)})
ANDROID_KEYCODES.update(
    {
        ",": 55,
        ".": 56,
        "-": 69,
        "=": 70,
        "[": 71,
        "]": 72,
        "\\": 73,
        ";": 74,
        "'": 75,
        "/": 76,
        "@": 77,
        "+": 81,
        "`": 68,
    }
)

MouseButton = Optional[Literal["left", "right", "middle"]]


def _parse_header(mm: mmap.mmap) -> dict:
    """把共享内存头部解析成字典，字段顺序与 C 端 struct sc_shm_header 一致。"""
    return dict(zip(_HEADER_KEYS, struct.unpack(HEADER_FMT, mm[:HEADER_SIZE_MIN])))


def _pick_free_port() -> int:
    """让操作系统分配一个空闲的本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ScrcpyClient:
    """启动一个 scrcpy 实例，提供读帧与 scrcpy 原生协议控制注入。

    控制方法签名与 kotonebot 的 ``ScrcpyControlChannel`` 一致，便于直接替换。
    默认保留窗口，用户可正常看见并操作；脚本注入与人工操作共用同一控制队列。

    典型用法::

        with ScrcpyClient("dist/win64/scrcpy.exe") as c:
            frame = c.read()              # BGR ndarray，或 None（无新帧）
            c.send_touch_down(500, 1200)
            c.send_touch_up(500, 1200)
            c.type_text("hello")
            c.key_down("enter")
            c.key_up("enter")
    """

    def __init__(
        self,
        scrcpy_exe: str,
        *,
        shm_name: Optional[str] = None,
        control_port: Optional[int] = None,
        show_window: bool = True,
        extra_args: Optional[list[str]] = None,
        startup_timeout: float = 20.0,
    ) -> None:
        self.scrcpy_exe = scrcpy_exe
        self.shm_name = shm_name or f"scrcpy_{uuid.uuid4().hex[:12]}"
        self.control_port = control_port or _pick_free_port()
        self.show_window = show_window
        self.extra_args = list(extra_args or [])
        self.startup_timeout = startup_timeout

        self._proc: Optional[subprocess.Popen] = None
        self._sock: Optional[socket.socket] = None
        self._mm: Optional[mmap.mmap] = None
        self._log: Deque[str] = collections.deque(maxlen=200)
        self._io_lock = threading.RLock()
        self._closed = False
        self._last_frame_id = 0
        self._mouse_position: Optional[tuple[int, int]] = None
        self._mouse_buttons = 0

        self._start()

    # ------------------------------------------------------------------ 启动
    def _start(self) -> None:
        cmd = [
            self.scrcpy_exe,
            f"--frame-sink=shm:{self.shm_name}",
            f"--control-tcp-port={self.control_port}",
        ]
        if not self.show_window:
            cmd.append("--no-window")
        cmd.extend(self.extra_args)

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._drain_logs, args=(self._proc,), daemon=True).start()
        self._wait_ready()

    def _drain_logs(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            self._log.append(line.rstrip("\r\n"))

    def _failed(self, what: str) -> RuntimeError:
        tail = "\n".join(self._log)
        code = self._proc.returncode if self._proc else "?"
        return RuntimeError(f"{what}（scrcpy 退出码={code}）：\n{tail}")

    def _abort(self, what: str) -> None:
        err = self._failed(what)
        self.close()
        raise err

    def _wait_ready(self) -> None:
        # 1) 等待命名共享内存出现并校验头部，再按实际大小重新映射。
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._abort("scrcpy 启动失败")
            mm = None
            try:
                mm = mmap.mmap(-1, 4096, tagname=self.shm_name, access=mmap.ACCESS_READ)
                hdr = _parse_header(mm)
                if hdr["magic"] != MAGIC or hdr["pixfmt"] != PIXFMT_I420:
                    raise ValueError("invalid shm header")
                total = hdr["header_size"] + hdr["slot_count"] * hdr["slot_size"]
                mm.close()
                mm = mmap.mmap(-1, total, tagname=self.shm_name, access=mmap.ACCESS_READ)
                self._mm = mm
                break
            except (OSError, ValueError, struct.error):
                if mm is not None:
                    try:
                        mm.close()
                    except Exception:
                        pass
                time.sleep(0.05)
        else:
            self._abort("等待共享内存超时")

        # 2) 等待控制桥监听端口可用。
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._abort("scrcpy 启动失败")
            try:
                sock = socket.create_connection(
                    ("127.0.0.1", self.control_port), timeout=0.3
                )
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._sock = sock
                return
            except OSError:
                time.sleep(0.05)
        self._abort("等待控制桥超时")

    # ------------------------------------------------------------------ 状态
    @property
    def logs(self) -> list[str]:
        return list(self._log)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def size(self) -> tuple[int, int]:
        """当前视频帧的宽高（旋转后会变化）。"""
        mm = self._mm
        if mm is None:
            raise RuntimeError("client is closed")
        hdr = _parse_header(mm)
        return int(hdr["width"]), int(hdr["height"])

    @property
    def last_frame_id(self) -> int:
        return self._last_frame_id

    # ------------------------------------------------------------------ 读帧
    def read(self):
        """读取最新一帧，返回 BGR ndarray；没有新帧时返回 None。"""
        mm = self._mm
        if mm is None:
            raise RuntimeError("client is closed")
        hdr = _parse_header(mm)
        idx = hdr["latest_index"]
        frame_id = hdr["latest_frame_id"]
        if idx < 0 or idx >= hdr["slot_count"] or frame_id <= self._last_frame_id:
            return None

        slot_off = hdr["header_size"] + idx * hdr["slot_size"]
        slot_id, _pts_us = struct.unpack_from(SLOT_HEADER_FMT, mm, slot_off)
        if slot_id != frame_id:
            return None

        width, height = int(hdr["width"]), int(hdr["height"])
        frame_bytes = width * height * 3 // 2
        payload = mm[
            slot_off + SLOT_HEADER_SIZE : slot_off + SLOT_HEADER_SIZE + frame_bytes
        ]
        yuv = np.frombuffer(payload, dtype=np.uint8)
        bgr = cv2.cvtColor(yuv.reshape((height * 3 // 2, width)), cv2.COLOR_YUV2BGR_I420)
        self._last_frame_id = int(frame_id)
        return bgr

    # ------------------------------------------------------------------ 控制
    def _socket(self) -> socket.socket:
        if self._sock is None:
            raise RuntimeError("client is closed")
        return self._sock

    def _send(self, payload: bytes) -> None:
        with self._io_lock:
            self._socket().sendall(payload)

    def _position_payload(self, x: int, y: int) -> tuple[int, int, int, int]:
        width, height = self.size
        x = min(max(int(round(x)), 0), width - 1)
        y = min(max(int(round(y)), 0), height - 1)
        return x, y, width, height

    def _mouse_position_or_center(self) -> tuple[int, int]:
        if self._mouse_position is not None:
            return self._mouse_position
        width, height = self.size
        return width // 2, height // 2

    @staticmethod
    def _button_mask(button: MouseButton) -> int:
        if button in (None, "left"):
            return BUTTON_PRIMARY
        if button == "right":
            return BUTTON_SECONDARY
        if button == "middle":
            return BUTTON_TERTIARY
        raise ValueError(f"Unsupported mouse button: {button}")

    @staticmethod
    def _encode_scroll_value(value: int) -> int:
        clamped = max(-16.0, min(16.0, float(value)))
        if clamped <= -16.0:
            return -0x8000
        if clamped >= 16.0:
            return 0x7FFF
        if clamped < 0:
            return int(round(clamped / 16.0 * 0x8000))
        return int(round(clamped / 16.0 * 0x7FFF))

    @staticmethod
    def _resolve_key(key: str) -> tuple[int, int]:
        if not key:
            raise ValueError("key must not be empty")
        if len(key) == 1:
            if key.isupper() and key.lower() in ANDROID_KEYCODES:
                return ANDROID_KEYCODES[key.lower()], META_SHIFT_ON
            if key in ANDROID_KEYCODES:
                return ANDROID_KEYCODES[key], 0
            if key.lower() in ANDROID_KEYCODES:
                return ANDROID_KEYCODES[key.lower()], 0
        normalized = key.lower()
        if normalized in ANDROID_KEYCODES:
            return ANDROID_KEYCODES[normalized], 0
        raise ValueError(f"Unsupported Android key for scrcpy: {key}")

    def _send_touch_packet(
        self,
        action: int,
        x: int,
        y: int,
        *,
        pointer_id: int,
        pressure: float,
        action_button: int = 0,
        buttons: int = 0,
    ) -> None:
        px, py, width, height = self._position_payload(x, y)
        pressure_u16 = min(max(int(round(pressure * 0xFFFF)), 0), 0xFFFF)
        self._send(
            struct.pack(
                ">BBQiiHHHII",
                CONTROL_MSG_INJECT_TOUCH_EVENT,
                action,
                pointer_id,
                px,
                py,
                width,
                height,
                pressure_u16,
                action_button,
                buttons,
            )
        )

    @staticmethod
    def _touch_pointer_id(contact_id: int) -> int:
        if contact_id < 0:
            raise ValueError("scrcpy contact_id must be non-negative")
        if contact_id >= SCRCPY_POINTER_ID_VIRTUAL_FINGER:
            raise ValueError("scrcpy contact_id collides with reserved pointer IDs")
        return contact_id

    def send_touch_down(self, x: int, y: int, *, contact_id: int = 0) -> None:
        """发送触摸按下事件。"""
        self._send_touch_packet(
            ACTION_DOWN, x, y,
            pointer_id=self._touch_pointer_id(contact_id), pressure=1.0,
        )

    def send_touch_move(self, x: int, y: int, *, contact_id: int = 0) -> None:
        """发送触摸移动事件。"""
        self._send_touch_packet(
            ACTION_MOVE, x, y,
            pointer_id=self._touch_pointer_id(contact_id), pressure=1.0,
        )

    def send_touch_up(self, x: int, y: int, *, contact_id: int = 0) -> None:
        """发送触摸抬起事件。"""
        self._send_touch_packet(
            ACTION_UP, x, y,
            pointer_id=self._touch_pointer_id(contact_id), pressure=0.0,
        )

    def move(self, x: int, y: int) -> None:
        """移动鼠标指针。"""
        self._mouse_position = (x, y)
        action = ACTION_MOVE if self._mouse_buttons else ACTION_HOVER_MOVE
        self._send_touch_packet(
            action, x, y,
            pointer_id=SCRCPY_POINTER_ID_MOUSE,
            pressure=1.0,
            buttons=self._mouse_buttons,
        )

    def button_down(self, button: MouseButton = None) -> None:
        """按下鼠标按键。"""
        x, y = self._mouse_position_or_center()
        button_mask = self._button_mask(button)
        self._mouse_position = (x, y)
        self._mouse_buttons |= button_mask
        self._send_touch_packet(
            ACTION_DOWN, x, y,
            pointer_id=SCRCPY_POINTER_ID_MOUSE,
            pressure=1.0,
            action_button=button_mask,
            buttons=self._mouse_buttons,
        )

    def button_up(self, button: MouseButton = None) -> None:
        """释放鼠标按键。"""
        x, y = self._mouse_position_or_center()
        button_mask = self._button_mask(button)
        self._mouse_buttons &= ~button_mask
        self._mouse_position = (x, y)
        self._send_touch_packet(
            ACTION_UP, x, y,
            pointer_id=SCRCPY_POINTER_ID_MOUSE,
            pressure=0.0,
            action_button=button_mask,
            buttons=self._mouse_buttons,
        )

    def scroll(self, *, dx: int = 0, dy: int = 0) -> None:
        """发送鼠标滚轮事件。"""
        x, y = self._mouse_position_or_center()
        px, py, width, height = self._position_payload(x, y)
        self._send(
            struct.pack(
                ">BiiHHhhI",
                CONTROL_MSG_INJECT_SCROLL_EVENT,
                px,
                py,
                width,
                height,
                self._encode_scroll_value(dx),
                self._encode_scroll_value(dy),
                self._mouse_buttons,
            )
        )

    def key_down(self, key: str) -> None:
        """发送按键按下事件。"""
        keycode, metastate = self._resolve_key(key)
        self._send(
            struct.pack(
                ">BBiii", CONTROL_MSG_INJECT_KEYCODE, ACTION_DOWN,
                keycode, 0, metastate,
            )
        )

    def key_up(self, key: str) -> None:
        """发送按键抬起事件。"""
        keycode, metastate = self._resolve_key(key)
        self._send(
            struct.pack(
                ">BBiii", CONTROL_MSG_INJECT_KEYCODE, ACTION_UP,
                keycode, 0, metastate,
            )
        )

    def type_text(self, text: str) -> None:
        """输入一段文本。"""
        data = text.encode("utf-8")
        if len(data) > 300:
            raise ValueError("scrcpy inject text is limited to 300 UTF-8 bytes")
        self._send(struct.pack(">BI", CONTROL_MSG_INJECT_TEXT, len(data)) + data)

    def start_app(self, name: str) -> None:
        """启动指定应用包。"""
        data = name.encode("utf-8")
        if len(data) > 0xFF:
            raise ValueError("start-app name is too long for scrcpy control message")
        self._send(struct.pack(">BB", CONTROL_MSG_START_APP, len(data)) + data)

    # ------------------------------------------------------------------ 清理
    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            proc, mm = self._proc, self._mm
            self._proc, self._mm = None, None

        if mm is not None:
            try:
                mm.close()
            except (BufferError, OSError, ValueError):
                pass
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            except OSError:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

    def __enter__(self) -> "ScrcpyClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
