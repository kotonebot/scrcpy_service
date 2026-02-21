# Scrcpy Frame Sink MVP Notes

## Overview
This patch adds a Windows-only frame export path from scrcpy client to named shared memory.
The goal is low-latency latest-frame access for Python automation while keeping original scrcpy input/control behavior.

## Added Features
- New CLI option: `--frame-sink shm:<name>`
- Client exports decoded video frames (I420/YUV420P) into a shared memory ring buffer
- Non-blocking writer behavior (drop old, keep latest)
- Existing control channel remains unchanged (touch/keyboard/text through scrcpy controller)
- New CLI option: `--control-tcp-port <port>` to expose local control bridge for Python scripts

## Shared Memory Format (MVP)
- Header contains:
  - magic/version
  - width/height
  - pixel format (I420)
  - ring slot count (fixed 3)
  - slot size
  - strides
  - latest index / latest frame id
- Each slot contains:
  - slot frame id
  - frame pts (us)
  - frame payload (I420 packed planes)

## Usage
### Run scrcpy with frame sink
```bash
scrcpy.exe --frame-sink shm:test --no-window --no-video-playback
```

### Run Python validation script
```bash
python tools/test_frame_sink_shm.py --name test --seconds 15
```

Optional preview:
```bash
python tools/test_frame_sink_shm.py --name test --show
```

### Enable control bridge and send commands from Python
Start scrcpy:
```bash
scrcpy.exe --frame-sink shm:test --control-tcp-port 27184 --no-window --no-video-playback
```

Tap:
```bash
python tools/scrcpy_control_client.py --port 27184 tap --x 500 --y 1200 --w 1080 --h 2400
```

Inject text:
```bash
python tools/scrcpy_control_client.py --port 27184 text --value \"hello\"
```

Send keycode (HOME=3):
```bash
python tools/scrcpy_control_client.py --port 27184 key --code 3 --mode click
```

## Build (Docker, win64)
Recommended (short command, builds from local source directly):
```powershell
powershell -ExecutionPolicy Bypass -File tools/build_windows_docker.ps1 -Target 64
```

First run automatically builds image `scrcpy-windows-local`, then compiles and outputs to:
`dist/win64/`

Manual equivalent:
```bash
docker build -t scrcpy-windows-local .
docker run --rm -v F:/scrcpy:/src -v F:/scrcpy/dist:/dist scrcpy-windows-local 64
```

## Modified Files
- `app/src/options.h`
- `app/src/options.c`
- `app/src/cli.c`
- `app/src/scrcpy.c`
- `app/src/control_bridge.h` (new)
- `app/src/control_bridge.c` (new)
- `app/src/frame_sink_shm.h` (new)
- `app/src/frame_sink_shm.c` (new)
- `app/meson.build`
- `app/tests/test_cli.c`
- `tools/test_frame_sink_shm.py` (new)
- `tools/scrcpy_control_client.py` (new)

## Notes
- `--frame-sink` is Windows-only in MVP.
- `--frame-sink` requires video capture enabled.
- No server/protocol changes were made.
- `--control-tcp-port` requires control enabled (do not use `--no-control`).
