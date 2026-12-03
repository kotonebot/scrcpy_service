#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ScrcpyClient：自动启动 scrcpy，读取共享内存帧，注入控制命令。

依赖 numpy 与 OpenCV（假定已安装）。仅 Windows 可用，因为 --frame-sink
依赖命名共享内存（CreateFileMapping / MapViewOfFile）。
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
from typing import Deque, Optional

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

# ---- 控制桥协议：与 app/src/control_bridge.c 一致 ----
CMD_TOUCH = 1
CMD_KEYCODE = 2
CMD_TEXT = 3
ACTION_DOWN, ACTION_UP, ACTION_MOVE = 0, 1, 2
KEY_DOWN, KEY_UP = 0, 1
POINTER_ID_GENERIC_FINGER = -2


def _parse_header(mm: mmap.mmap) -> dict:
    """把共享内存头部解析成字典，字段顺序与 C 端 struct sc_shm_header 一致。"""
    return dict(zip(_HEADER_KEYS, struct.unpack(HEADER_FMT, mm[:HEADER_SIZE_MIN])))


def _pick_free_port() -> int:
    """让操作系统分配一个空闲的本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ScrcpyClient:
    """启动一个 scrcpy 实例，并提供读帧与注入控制的接口。

    典型用法::

        with ScrcpyClient("dist/win64/scrcpy.exe") as c:
            frame = c.read()      # BGR ndarray，或 None（无新帧）
            c.tap(500, 1200)
            c.text("hello")
            c.key(3)              # Android KEYCODE_HOME

    默认保留窗口，用户可正常看见并操作；脚本注入与人工操作共用同一控制队列。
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
        """读取最新一帧，返回 BGR ndarray；没有新帧时返回 None。

        写入端使用 3-slot 环形缓冲；这里用 latest_frame_id 与 slot 内的
        frame_id 双重校验，避免读到正在切换的半帧数据。
        """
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

    def touch(
        self,
        action: int,
        x: int,
        y: int,
        pointer_id: int = POINTER_ID_GENERIC_FINGER,
    ) -> None:
        """发送一次触摸动作。坐标使用视频分辨率坐标系。"""
        width, height = self.size
        if not (0 <= x <= width and 0 <= y <= height):
            raise ValueError(f"坐标越界: ({x}, {y})，视频尺寸 {width}x{height}")
        pkt = struct.pack(
            "<BBqiiHH", CMD_TOUCH, action, pointer_id, x, y, width, height
        )
        with self._io_lock:
            self._socket().sendall(pkt)

    def tap(
        self,
        x: int,
        y: int,
        hold_ms: int = 30,
        pointer_id: int = POINTER_ID_GENERIC_FINGER,
    ) -> None:
        self.touch(ACTION_DOWN, x, y, pointer_id)
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        self.touch(ACTION_UP, x, y, pointer_id)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        steps: int = 12,
        step_ms: int = 8,
        pointer_id: int = POINTER_ID_GENERIC_FINGER,
    ) -> None:
        steps = max(1, steps)
        self.touch(ACTION_DOWN, x1, y1, pointer_id)
        for i in range(1, steps):
            t = i / steps
            self.touch(
                ACTION_MOVE,
                int(x1 + (x2 - x1) * t),
                int(y1 + (y2 - y1) * t),
                pointer_id,
            )
            if step_ms > 0:
                time.sleep(step_ms / 1000.0)
        self.touch(ACTION_UP, x2, y2, pointer_id)

    def _send_key(self, action: int, keycode: int, metastate: int, repeat: int) -> None:
        pkt = struct.pack("<BBIII", CMD_KEYCODE, action, keycode, metastate, repeat)
        with self._io_lock:
            self._socket().sendall(pkt)

    def key(
        self,
        keycode: int,
        mode: str = "click",
        metastate: int = 0,
        repeat: int = 0,
        delay_ms: int = 20,
    ) -> None:
        if mode not in ("down", "up", "click"):
            raise ValueError("mode must be one of: down, up, click")
        if mode in ("down", "click"):
            self._send_key(KEY_DOWN, keycode, metastate, repeat)
        if mode == "click" and delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        if mode in ("up", "click"):
            self._send_key(KEY_UP, keycode, metastate, repeat)

    def text(self, value: str) -> None:
        data = value.encode("utf-8")
        if not data or len(data) > 300:
            raise ValueError("text length must be 1..300 bytes in UTF-8")
        with self._io_lock:
            self._socket().sendall(struct.pack("<BH", CMD_TEXT, len(data)) + data)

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
