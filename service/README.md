# scrcpy_service fork 说明

本 fork 基于 scrcpy，在**不改动 server 端与 scrcpy 协议**的前提下，为 Windows 平台补充了三项能力，目标是把 scrcpy 变成可被 Python 自动化程序驱动的低延迟 Android 控制后端。所有新增内容集中在 `service/` 目录。

---

## 一、本 fork 引入了什么

### 1. 共享内存帧输出：`--frame-sink shm:<name>`

- 新增 `app/src/frame_sink_shm.c/.h`，把一个 `frame_sink` 挂到 `video_decoder.frame_source`，将解码后的帧（I420 / YUV420P）导出到 Windows 命名共享内存。
- 采用 **3 个 slot 的环形缓冲**，非阻塞写入、丢弃旧帧保留最新帧，适合"读当前画面"而非录像。
- 跨进程同步使用 `InterlockedExchange` / `MemoryBarrier` 原子发布 `latest_index` 与 `latest_frame_id`，读者可校验帧一致性。
- 与窗口显示**并存**：窗口 `screen.frame_sink` 和共享内存 `frame_sink_shm` 是同一 frame source 上并列注册的两个 sink（上限正好 2 个）。
- 共享内存头部（小端，`<11Iiq`，56 字节）：`magic="SCFS"`、version、header_size、width、height、pixfmt(0=I420)、slot_count(3)、slot_size、Y/U/V stride、latest_index、latest_frame_id；每个 slot 头部为 `<qq`（frame_id、pts_us），后跟紧凑排布的 `width*height*3/2` 字节帧数据。

### 2. 本地控制 TCP 桥：`--control-tcp-port <port>`

- 新增 `app/src/control_bridge.c/.h`，在 `127.0.0.1:<port>` 接受单个客户端连接，把收到的命令转换成原生 `sc_control_msg` 推入现有 controller。
- 与窗口鼠标键盘输入**共用同一个控制队列**，线程安全，脚本注入与人工操作可同时进行。
- 使用 **scrcpy 原生控制协议（大端）**，与官方 client→server 消息格式一致，仅暴露 kotonebot 使用的 5 种消息（1 字节 type + 载荷）：

  | type | 消息 | 载荷 |
  |---|---|---|
  | 0 | INJECT_KEYCODE | action(1B) + keycode(4B) + repeat(4B) + metastate(4B) |
  | 1 | INJECT_TEXT | length(4B) + UTF-8 字节（1–300B） |
  | 2 | INJECT_TOUCH_EVENT | action(1B) + pointer_id(8B) + x(4B) + y(4B) + w(2B) + h(2B) + pressure(2B) + action_button(4B) + buttons(4B) |
  | 3 | INJECT_SCROLL_EVENT | x(4B) + y(4B) + w(2B) + h(2B) + hscroll(2B) + vscroll(2B) + buttons(4B) |
  | 16 | START_APP | length(1B) + 包名（1–255B） |

- 字段编码与 `app/src/control_msg.c` 的序列化完全互逆：`pressure = u16/0xffff`，滚动值为 `sc_float_to_i16fp(v/16)` 的定点数。保留指针 id：鼠标 `-1`、通用手指 `-2`、虚拟手指 `-3`。

### 3. Win64 交叉编译：Docker + GitHub Action

- `../Dockerfile`：Debian bookworm + mingw-w64 + OpenJDK 17，使用阿里云 apt 镜像加速，并自动去除挂载源码中的 CRLF；输出 `dist/win32`、`dist/win64`。
- `build_windows_docker.ps1`：一键构建脚本，按需构建镜像并调用 `release/build_windows.sh`。
- `../.github/workflows/build-win64.yml`：手动触发构建 Win64，校验 `scrcpy.exe` / `avcodec-61.dll` / `adb.exe`，上传 artifact。

---

## 二、使用方式

### 2.1 命令行

保留窗口（用户可见可操作，脚本同时注入）：

```bash
scrcpy.exe --frame-sink shm:test --control-tcp-port 27184
```

无人值守（无窗口、无视频播放）：

```bash
scrcpy.exe --frame-sink shm:test --control-tcp-port 27184 --no-window --no-video-playback
```

### 2.2 Python 库 `ScrcpyClient`

`scrcpy_client.py` 封装了进程启动、帧读取和全部控制命令，默认保留窗口。依赖 `numpy`、`opencv-python`（假定已安装）：

```bash
pip install numpy opencv-python
```

```python
from scrcpy_client import ScrcpyClient

with ScrcpyClient("dist/win64/scrcpy.exe") as c:
    frame = c.read()          # BGR ndarray；无新帧时返回 None
    if frame is not None:
        print(frame.shape)    # (height, width, 3)

    c.send_touch_down(500, 1200)
    c.send_touch_up(500, 1200)
    c.move(500, 600); c.button_down(); c.button_up()   # 鼠标
    c.scroll(dy=1)
    c.type_text("hello")
    c.key_down("enter"); c.key_up("enter")
    c.start_app("com.android.settings")
```

控制方法签名与 kotonebot 的 `ScrcpyControlChannel` 一致：`send_touch_down/move/up`、`move`、`button_down/up`、`scroll`、`key_down/up`、`type_text`、`start_app`。坐标使用 `c.size` 给出的视频分辨率。

构造参数：

| 参数 | 说明 |
|---|---|
| `scrcpy_exe` | scrcpy.exe 路径（必填） |
| `shm_name` | 共享内存名，默认随机生成 |
| `control_port` | 控制桥端口，默认由系统分配空闲端口 |
| `show_window` | 是否保留窗口，默认 `True` |
| `extra_args` | 追加传给 scrcpy 的参数列表 |
| `startup_timeout` | 等待就绪的超时秒数，默认 20 |

### 2.3 约束

- `--frame-sink` 仅 Windows，要求开启视频捕获，不能与 `--no-video` 同用。
- `--control-tcp-port` 要求控制通道开启，不能与 `--no-control` 同用。
- `video_decoder.frame_source` 最多 2 个 sink；"窗口 + 共享内存"正好占满，不宜再叠加第三个同类 sink。
- 控制坐标使用**视频分辨率坐标系**，窗口缩放时需自行换算；脚本注入不受窗口焦点影响，人工操作需要窗口聚焦。

---

## 三、测试步骤

### 3.1 共享内存帧输出

终端 1 启动 scrcpy：

```bash
scrcpy.exe --frame-sink shm:test --no-window --no-video-playback
```

终端 2 运行验证脚本（位于本目录）：

```bash
python test_frame_sink_shm.py --name test --seconds 15
python test_frame_sink_shm.py --name test --show          # OpenCV 预览，按 q 退出
python test_frame_sink_shm.py --name test --save out.mp4  # 保存为视频
```

脚本会打印连接参数、实际帧率与丢弃帧数；若一帧都没读到则以退出码 1 结束。

### 3.2 控制桥

按 2.1 启动带 `--control-tcp-port` 的 scrcpy 后，用 `ScrcpyClient` 发送触摸（含多点）、鼠标按键、滚轮、按键、文本、start-app 命令，观察设备响应。

### 3.3 构建 Windows 二进制

在本目录执行（首次会自动构建 Docker 镜像）：

```powershell
powershell -ExecutionPolicy Bypass -File build_windows_docker.ps1 -Target 64
```

`-Target` 可选 `32`、`64`、`both`；产物位于仓库根目录的 `dist/win64/`。手动等价流程：

```bash
docker build -t scrcpy-windows-local <repo-root>
docker run --rm -v <repo-root>:/src -v <repo-root>/dist:/dist scrcpy-windows-local 64
```

也可在 GitHub 仓库中手动触发 **Build Win64 Binary** workflow，从 artifacts 下载编译产物。
