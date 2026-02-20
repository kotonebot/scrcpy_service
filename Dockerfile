# Dockerfile for cross-compiling scrcpy for Windows from local source
# Based on Debian bookworm
#
# Usage (from repo root on Windows):
#   docker build -t scrcpy-windows-local .
#   docker run --rm -v F:/scrcpy:/src -v F:/scrcpy/dist:/dist scrcpy-windows-local 64
#
# Output:
#   - dist/win32/
#   - dist/win64/

FROM debian:bookworm

# Avoid interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Use Aliyun mirror for faster package download in China
RUN sed -i 's/deb.debian.org/mirrors.aliyun.com/g' /etc/apt/sources.list.d/debian.sources

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    wget \
    unzip \
    pkg-config \
    meson \
    ninja-build \
    python3 \
    python3-pip \
    ca-certificates \
    mingw-w64 \
    mingw-w64-tools \
    libz-mingw-w64-dev \
    openjdk-17-jdk \
    yasm \
    nasm \
    autoconf \
    automake \
    libtool \
    && rm -rf /var/lib/apt/lists/*

# Set Java environment
ENV JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
ENV PATH="$JAVA_HOME/bin:$PATH"

# Build script
COPY <<'SCRIPT' /usr/local/bin/build-scrcpy-windows
#!/bin/bash
set -euo pipefail

TARGETS="${1:-${TARGET:-64}}"
if [ "$TARGETS" = "both" ]; then
    TARGETS="32 64"
fi

SRC_DIR="${SCRCPY_SRC_DIR:-/src}"
OUT_DIR="${SCRCPY_DIST_DIR:-/dist}"
WORK_DIR="/tmp/scrcpy-build"

if [ ! -d "$SRC_DIR" ]; then
    echo "ERROR: source directory not found: $SRC_DIR" >&2
    exit 1
fi

rm -rf "$WORK_DIR"
mkdir -p "$WORK_DIR"
cp -a "$SRC_DIR"/. "$WORK_DIR"/

# Mounted Windows files may contain CRLF, which breaks bash scripts in Linux.
find "$WORK_DIR" -type f \
    \( -name "*.sh" -o -name "gradlew" \) \
    -exec sed -i 's/\r$//' {} +
if [ -d "$WORK_DIR/release" ]; then
    find "$WORK_DIR/release" -type f -exec sed -i 's/\r$//' {} +
fi
if [ -d "$WORK_DIR/app/deps" ]; then
    find "$WORK_DIR/app/deps" -type f -exec sed -i 's/\r$//' {} +
fi

cd "$WORK_DIR"

for BITS in $TARGETS; do
    case "$BITS" in
        32)
            WINXX=win32
            ;;
        64)
            WINXX=win64
            ;;
        *)
            echo "ERROR: TARGET must be 32, 64, or both" >&2
            exit 1
            ;;
    esac

    echo "Building $WINXX from $SRC_DIR..."
    bash release/build_windows.sh "$BITS"

    SRC_DIST="$WORK_DIR/release/work/build-$WINXX/dist"
    if [ ! -d "$SRC_DIST" ]; then
        echo "ERROR: expected build output not found: $SRC_DIST" >&2
        exit 1
    fi

    mkdir -p "$OUT_DIR/$WINXX"
    cp -a "$SRC_DIST"/. "$OUT_DIR/$WINXX/"
    echo "$WINXX build complete -> $OUT_DIR/$WINXX"
done

echo "All builds completed successfully!"
SCRIPT

RUN chmod +x /usr/local/bin/build-scrcpy-windows

WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/build-scrcpy-windows"]
CMD ["64"]
