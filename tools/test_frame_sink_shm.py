#!/usr/bin/env python3
import argparse
import mmap
import struct
import sys
import time

try:
    import numpy as np
except ImportError:
    print("Missing dependency: numpy", file=sys.stderr)
    sys.exit(2)


MAGIC = 0x53434653  # "SCFS"
PIXFMT_I420 = 0
HEADER_FMT = "<11Iiq"
HEADER_SIZE_MIN = struct.calcsize(HEADER_FMT)
SLOT_HEADER_FMT = "<qq"
SLOT_HEADER_SIZE = struct.calcsize(SLOT_HEADER_FMT)


def open_mapping(name: str):
    # Map a small prefix first, then remap to exact size from header.
    mm = mmap.mmap(-1, 4096, tagname=name, access=mmap.ACCESS_READ)
    hdr = mm[:HEADER_SIZE_MIN]
    fields = struct.unpack(HEADER_FMT, hdr)
    (
        magic,
        version,
        header_size,
        width,
        height,
        pixfmt,
        slot_count,
        slot_size,
        y_stride,
        u_stride,
        v_stride,
        latest_index,
        latest_frame_id,
    ) = fields

    if magic != MAGIC:
        raise RuntimeError(f"Invalid magic: 0x{magic:08x}")
    if pixfmt != PIXFMT_I420:
        raise RuntimeError(f"Unsupported pixfmt={pixfmt}, expect I420(0)")
    if header_size < HEADER_SIZE_MIN:
        raise RuntimeError(f"Invalid header_size={header_size}")
    if slot_count == 0 or slot_size < SLOT_HEADER_SIZE:
        raise RuntimeError("Invalid slot metadata")

    total_size = header_size + slot_count * slot_size
    mm.close()
    mm = mmap.mmap(-1, total_size, tagname=name, access=mmap.ACCESS_READ)

    meta = {
        "version": version,
        "header_size": header_size,
        "width": width,
        "height": height,
        "slot_count": slot_count,
        "slot_size": slot_size,
        "y_stride": y_stride,
        "u_stride": u_stride,
        "v_stride": v_stride,
        "total_size": total_size,
    }
    return mm, meta


def parse_header(buf: bytes):
    fields = struct.unpack(HEADER_FMT, buf[:HEADER_SIZE_MIN])
    return {
        "magic": fields[0],
        "version": fields[1],
        "header_size": fields[2],
        "width": fields[3],
        "height": fields[4],
        "pixfmt": fields[5],
        "slot_count": fields[6],
        "slot_size": fields[7],
        "y_stride": fields[8],
        "u_stride": fields[9],
        "v_stride": fields[10],
        "latest_index": fields[11],
        "latest_frame_id": fields[12],
    }


def extract_i420_packed(frame_data: memoryview, h):
    # Writer uses tight I420 strides (Y: w, U: w/2, V: w/2), so payload is packed.
    return np.frombuffer(frame_data, dtype=np.uint8)


def main():
    parser = argparse.ArgumentParser(
        description="Test scrcpy frame sink shared memory (I420 ring buffer)"
    )
    parser.add_argument("--name", required=True, help="Shared memory name (without shm:)")
    parser.add_argument("--seconds", type=float, default=10.0, help="Run duration")
    parser.add_argument("--show", action="store_true", help="Preview frames via OpenCV")
    parser.add_argument("--save", help="Optional output video file path (.mp4/.avi)")
    args = parser.parse_args()

    mm, meta = open_mapping(args.name)
    width = meta["width"]
    height = meta["height"]
    start = time.time()
    last_id = -1
    frames = 0
    drops = 0

    cv2 = None
    writer = None
    if args.show or args.save:
        try:
            import cv2  # type: ignore
        except ImportError:
            print("OpenCV not installed, disabling --show/--save", file=sys.stderr)
            args.show = False
            args.save = None

    if args.save and cv2 is not None:
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(args.save, fourcc, 60.0, (width, height))

    print(
        f"Connected: name={args.name} size={width}x{height} slots={meta['slot_count']} "
        f"slot_size={meta['slot_size']} version={meta['version']}"
    )

    while True:
        if args.seconds > 0 and (time.time() - start) >= args.seconds:
            break

        header = parse_header(mm[:HEADER_SIZE_MIN])
        idx = header["latest_index"]
        latest_id = header["latest_frame_id"]
        if idx < 0:
            time.sleep(0.001)
            continue

        slot_off = header["header_size"] + idx * header["slot_size"]
        slot_hdr = mm[slot_off : slot_off + SLOT_HEADER_SIZE]
        slot_id, pts_us = struct.unpack(SLOT_HEADER_FMT, slot_hdr)
        if slot_id <= 0 or slot_id != latest_id:
            # Writer may be switching slots while reading; retry.
            continue

        payload_off = slot_off + SLOT_HEADER_SIZE
        width = header["width"]
        height = header["height"]
        frame_bytes = width * height * 3 // 2
        payload = mm[payload_off : payload_off + frame_bytes]

        if last_id >= 0 and slot_id > last_id + 1:
            drops += slot_id - last_id - 1
        if slot_id != last_id:
            frames += 1
            last_id = slot_id

            if cv2 is not None and (args.show or writer is not None):
                if args.save and writer is not None:
                    # Reopen writer if frame size changed (e.g. on rotation)
                    if int(writer.get(cv2.CAP_PROP_FRAME_WIDTH)) != width or int(
                        writer.get(cv2.CAP_PROP_FRAME_HEIGHT)
                    ) != height:
                        writer.release()
                        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                        writer = cv2.VideoWriter(args.save, fourcc, 60.0, (width, height))
                yuv = extract_i420_packed(payload, height).reshape((height * 3 // 2, width))
                bgr = cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)
                if writer is not None:
                    writer.write(bgr)
                if args.show:
                    cv2.imshow("scrcpy frame-sink test", bgr)
                    if cv2.waitKey(1) & 0xFF == ord("q"):
                        break

        time.sleep(0.0005)

    elapsed = max(time.time() - start, 1e-6)
    fps = frames / elapsed
    print(
        f"Done: elapsed={elapsed:.2f}s frames={frames} fps={fps:.2f} "
        f"last_frame_id={last_id} dropped={drops}"
    )

    if writer is not None:
        writer.release()
    if cv2 is not None and args.show:
        cv2.destroyAllWindows()
    mm.close()

    # Basic pass/fail signal for automation
    if frames <= 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
