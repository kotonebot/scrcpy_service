#!/usr/bin/env python3
import argparse
import socket
import struct
import time


CMD_TOUCH = 1
CMD_KEYCODE = 2
CMD_TEXT = 3

# android.view.MotionEvent actions
ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

# android.view.KeyEvent actions
KEY_DOWN = 0
KEY_UP = 1

# scrcpy generic finger id: UINT64_C(-2)
POINTER_ID_GENERIC_FINGER = -2


class ScrcpyControlClient:
    def __init__(self, host: str, port: int):
        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        self.sock.close()

    def send_touch(self, action: int, pointer_id: int, x: int, y: int, w: int, h: int):
        pkt = struct.pack("<BBqiiHH", CMD_TOUCH, action, pointer_id, x, y, w, h)
        self.sock.sendall(pkt)

    def send_keycode(self, action: int, keycode: int, metastate: int = 0, repeat: int = 0):
        pkt = struct.pack("<BBIII", CMD_KEYCODE, action, keycode, metastate, repeat)
        self.sock.sendall(pkt)

    def send_text(self, text: str):
        data = text.encode("utf-8")
        if not data or len(data) > 300:
            raise ValueError("text length must be 1..300 bytes in UTF-8")
        pkt = struct.pack("<BH", CMD_TEXT, len(data)) + data
        self.sock.sendall(pkt)


def main():
    parser = argparse.ArgumentParser(description="Send control commands to scrcpy control TCP bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_touch = sub.add_parser("touch", help="send one touch action")
    p_touch.add_argument("--action", choices=["down", "move", "up"], required=True)
    p_touch.add_argument("--x", type=int, required=True)
    p_touch.add_argument("--y", type=int, required=True)
    p_touch.add_argument("--w", type=int, required=True, help="video width")
    p_touch.add_argument("--h", type=int, required=True, help="video height")
    p_touch.add_argument("--id", type=int, default=POINTER_ID_GENERIC_FINGER)

    p_tap = sub.add_parser("tap", help="tap once")
    p_tap.add_argument("--x", type=int, required=True)
    p_tap.add_argument("--y", type=int, required=True)
    p_tap.add_argument("--w", type=int, required=True, help="video width")
    p_tap.add_argument("--h", type=int, required=True, help="video height")
    p_tap.add_argument("--id", type=int, default=POINTER_ID_GENERIC_FINGER)
    p_tap.add_argument("--hold-ms", type=int, default=30)

    p_swipe = sub.add_parser("swipe", help="swipe linearly")
    p_swipe.add_argument("--x1", type=int, required=True)
    p_swipe.add_argument("--y1", type=int, required=True)
    p_swipe.add_argument("--x2", type=int, required=True)
    p_swipe.add_argument("--y2", type=int, required=True)
    p_swipe.add_argument("--w", type=int, required=True)
    p_swipe.add_argument("--h", type=int, required=True)
    p_swipe.add_argument("--id", type=int, default=POINTER_ID_GENERIC_FINGER)
    p_swipe.add_argument("--steps", type=int, default=12)
    p_swipe.add_argument("--step-ms", type=int, default=8)

    p_key = sub.add_parser("key", help="send keycode")
    p_key.add_argument("--code", type=int, required=True, help="Android keycode integer")
    p_key.add_argument("--mode", choices=["down", "up", "click"], default="click")
    p_key.add_argument("--metastate", type=int, default=0)
    p_key.add_argument("--repeat", type=int, default=0)
    p_key.add_argument("--delay-ms", type=int, default=20)

    p_text = sub.add_parser("text", help="inject UTF-8 text")
    p_text.add_argument("--value", required=True)

    args = parser.parse_args()
    client = ScrcpyControlClient(args.host, args.port)
    try:
        if args.cmd == "touch":
            action_map = {"down": ACTION_DOWN, "move": ACTION_MOVE, "up": ACTION_UP}
            client.send_touch(action_map[args.action], args.id, args.x, args.y, args.w, args.h)
        elif args.cmd == "tap":
            client.send_touch(ACTION_DOWN, args.id, args.x, args.y, args.w, args.h)
            time.sleep(max(args.hold_ms, 0) / 1000.0)
            client.send_touch(ACTION_UP, args.id, args.x, args.y, args.w, args.h)
        elif args.cmd == "swipe":
            steps = max(args.steps, 1)
            client.send_touch(ACTION_DOWN, args.id, args.x1, args.y1, args.w, args.h)
            for i in range(1, steps):
                t = i / steps
                x = int(args.x1 + (args.x2 - args.x1) * t)
                y = int(args.y1 + (args.y2 - args.y1) * t)
                client.send_touch(ACTION_MOVE, args.id, x, y, args.w, args.h)
                time.sleep(max(args.step_ms, 0) / 1000.0)
            client.send_touch(ACTION_UP, args.id, args.x2, args.y2, args.w, args.h)
        elif args.cmd == "key":
            if args.mode in ("down", "click"):
                client.send_keycode(KEY_DOWN, args.code, args.metastate, args.repeat)
            if args.mode == "click":
                time.sleep(max(args.delay_ms, 0) / 1000.0)
            if args.mode in ("up", "click"):
                client.send_keycode(KEY_UP, args.code, args.metastate, args.repeat)
        elif args.cmd == "text":
            client.send_text(args.value)
    finally:
        client.close()


if __name__ == "__main__":
    main()
