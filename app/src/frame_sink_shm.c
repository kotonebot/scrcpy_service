#include "frame_sink_shm.h"

#include <assert.h>
#include <inttypes.h>
#include <string.h>
#include <windows.h>

#include "util/log.h"
#include "util/str.h"

/** Downcast frame_sink to sc_frame_sink_shm */
#define DOWNCAST(SINK) container_of(SINK, struct sc_frame_sink_shm, frame_sink)

#define SC_SHM_MAGIC 0x53434653u // "SCFS"
#define SC_SHM_VERSION 1u
#define SC_SHM_PIXFMT_I420 0u
#define SC_SHM_SLOT_COUNT 3u

struct sc_shm_header {
    uint32_t magic;
    uint32_t version;
    uint32_t header_size;
    uint32_t width;
    uint32_t height;
    uint32_t pixfmt;
    uint32_t slot_count;
    uint32_t slot_size;
    uint32_t y_stride;
    uint32_t u_stride;
    uint32_t v_stride;
    volatile LONG latest_index; // -1 if no frame
    volatile LONG64 latest_frame_id;
};

struct sc_shm_slot_header {
    volatile LONG64 frame_id;
    LONG64 pts_us;
};

static inline struct sc_shm_header *
sc_frame_sink_shm_get_header(struct sc_frame_sink_shm *sink) {
    return (struct sc_shm_header *) sink->addr;
}

static inline struct sc_shm_slot_header *
sc_frame_sink_shm_get_slot(struct sc_frame_sink_shm *sink, uint32_t index) {
    size_t offset = sizeof(struct sc_shm_header) + (size_t) index * sink->slot_size;
    return (struct sc_shm_slot_header *) (sink->addr + offset);
}

static bool
sc_frame_sink_shm_copy_plane(uint8_t *dst, size_t dst_stride, const uint8_t *src,
                             int src_stride, uint32_t width, uint32_t height) {
    if (src_stride < 0) {
        src += (size_t) (height - 1) * (size_t) -src_stride;
        src_stride = -src_stride;
    }

    if ((uint32_t) src_stride < width) {
        LOGE("Invalid frame stride");
        return false;
    }

    for (uint32_t row = 0; row < height; ++row) {
        memcpy(dst + row * dst_stride, src + (size_t) row * src_stride, width);
    }

    return true;
}

static bool
sc_frame_sink_shm_copy_i420(struct sc_frame_sink_shm *sink,
                            struct sc_shm_slot_header *slot,
                            const AVFrame *frame) {
    assert(frame);
    int frame_width = frame->width;
    int frame_height = frame->height;
    if (frame_width <= 0 || frame_height <= 0
            || (frame_width & 1) || (frame_height & 1)) {
        LOGE("Invalid frame size for shm sink: %dx%d", frame_width, frame_height);
        return false;
    }

    if (frame->format != AV_PIX_FMT_YUV420P) {
        LOGE("Unsupported frame format for shm sink: %d", frame->format);
        return false;
    }

    uint32_t width = (uint32_t) frame_width;
    uint32_t height = (uint32_t) frame_height;
    size_t frame_size = (size_t) width * height * 3 / 2;
    size_t max_frame_size = sink->slot_size - sizeof(struct sc_shm_slot_header);
    if (frame_size > max_frame_size) {
        LOGE("Frame too large for shm sink: %ux%u (%zu > %zu bytes)",
             width, height, frame_size, max_frame_size);
        return false;
    }

    if (!frame->data[0] || !frame->data[1] || !frame->data[2]) {
        LOGE("Invalid frame planes for shm sink");
        return false;
    }

    uint8_t *data = (uint8_t *) (slot + 1);
    uint32_t y_stride = width;
    uint32_t u_stride = width / 2;
    uint32_t v_stride = width / 2;
    uint32_t y_height = height;
    uint32_t c_height = height / 2;
    size_t y_size = (size_t) y_stride * y_height;
    size_t u_size = (size_t) u_stride * c_height;

    bool ok = sc_frame_sink_shm_copy_plane(data, y_stride, frame->data[0],
                                           frame->linesize[0], width,
                                           y_height);
    if (!ok) {
        return false;
    }

    ok = sc_frame_sink_shm_copy_plane(data + y_size, u_stride, frame->data[1],
                                      frame->linesize[1], width / 2,
                                      c_height);
    if (!ok) {
        return false;
    }

    return sc_frame_sink_shm_copy_plane(data + y_size + u_size, v_stride,
                                        frame->data[2], frame->linesize[2],
                                        width / 2, c_height);
}

static int
run_frame_sink_shm(void *data) {
    struct sc_frame_sink_shm *sink = data;
    struct sc_shm_header *header = sc_frame_sink_shm_get_header(sink);

    for (;;) {
        sc_mutex_lock(&sink->mutex);
        while (!sink->stopped && !sink->has_frame) {
            sc_cond_wait(&sink->cond, &sink->mutex);
        }

        if (sink->stopped) {
            sc_mutex_unlock(&sink->mutex);
            break;
        }

        sink->has_frame = false;
        sc_mutex_unlock(&sink->mutex);

        sc_frame_buffer_consume(&sink->fb, sink->frame);

        LONG current_index = header->latest_index;
        uint32_t index = current_index >= 0
                       ? ((uint32_t) current_index + 1) % sink->slot_count
                       : 0;

        struct sc_shm_slot_header *slot = sc_frame_sink_shm_get_slot(sink, index);
        bool ok = sc_frame_sink_shm_copy_i420(sink, slot, sink->frame);
        if (!ok) {
            av_frame_unref(sink->frame);
            continue;
        }

        uint32_t width = (uint32_t) sink->frame->width;
        uint32_t height = (uint32_t) sink->frame->height;
        LONG64 pts_us = sink->frame->pts == AV_NOPTS_VALUE ? -1 : sink->frame->pts;
        slot->pts_us = pts_us;

        uint64_t frame_id = ++sink->frame_id;
        header->width = width;
        header->height = height;
        header->y_stride = width;
        header->u_stride = width / 2;
        header->v_stride = width / 2;
        MemoryBarrier();
        InterlockedExchange64(&slot->frame_id, (LONG64) frame_id);
        MemoryBarrier();
        InterlockedExchange(&header->latest_index, (LONG) index);
        InterlockedExchange64(&header->latest_frame_id, (LONG64) frame_id);

        av_frame_unref(sink->frame);
    }

    LOGD("Frame sink shm thread ended");
    return 0;
}

static bool
sc_frame_sink_shm_open(struct sc_frame_sink_shm *sink, const AVCodecContext *ctx) {
    assert(ctx);
    if (ctx->pix_fmt != AV_PIX_FMT_YUV420P) {
        LOGE("Frame sink shm only supports YUV420P");
        return false;
    }

    if (ctx->width <= 0 || ctx->height <= 0 || (ctx->width & 1)
            || (ctx->height & 1)) {
        LOGE("Frame sink shm requires even frame size, got %dx%d",
             ctx->width, ctx->height);
        return false;
    }

    sink->width = (uint32_t) ctx->width;
    sink->height = (uint32_t) ctx->height;
    sink->slot_count = SC_SHM_SLOT_COUNT;
    size_t frame_size = (size_t) sink->width * sink->height * 3 / 2;
    sink->slot_size = (uint32_t) (sizeof(struct sc_shm_slot_header) + frame_size);

    size_t total_size = sizeof(struct sc_shm_header)
                      + (size_t) sink->slot_count * sink->slot_size;
    sink->mapping_size = total_size;

    bool ok = sc_frame_buffer_init(&sink->fb);
    if (!ok) {
        return false;
    }

    ok = sc_mutex_init(&sink->mutex);
    if (!ok) {
        goto error_frame_buffer_destroy;
    }

    ok = sc_cond_init(&sink->cond);
    if (!ok) {
        goto error_mutex_destroy;
    }

    sink->frame = av_frame_alloc();
    if (!sink->frame) {
        LOG_OOM();
        goto error_cond_destroy;
    }

    HANDLE mapping = CreateFileMappingA(INVALID_HANDLE_VALUE, NULL,
                                        PAGE_READWRITE,
                                        (DWORD) (total_size >> 32),
                                        (DWORD) total_size, sink->name);
    if (!mapping) {
        LOGE("Could not create shared memory \"%s\" (error=%lu)",
             sink->name, GetLastError());
        goto error_av_frame_free;
    }

    uint8_t *addr = MapViewOfFile(mapping, FILE_MAP_ALL_ACCESS, 0, 0, total_size);
    if (!addr) {
        LOGE("Could not map shared memory \"%s\" (error=%lu)",
             sink->name, GetLastError());
        CloseHandle(mapping);
        goto error_av_frame_free;
    }

    sink->mapping = mapping;
    sink->addr = addr;
    sink->frame_id = 0;
    sink->has_frame = false;
    sink->stopped = false;

    memset(addr, 0, total_size);
    struct sc_shm_header *header = sc_frame_sink_shm_get_header(sink);
    header->magic = SC_SHM_MAGIC;
    header->version = SC_SHM_VERSION;
    header->header_size = sizeof(struct sc_shm_header);
    header->width = sink->width;
    header->height = sink->height;
    header->pixfmt = SC_SHM_PIXFMT_I420;
    header->slot_count = sink->slot_count;
    header->slot_size = sink->slot_size;
    header->y_stride = sink->width;
    header->u_stride = sink->width / 2;
    header->v_stride = sink->width / 2;
    header->latest_index = -1;
    header->latest_frame_id = 0;

    ok = sc_thread_create(&sink->thread, run_frame_sink_shm, "scrcpy-shm", sink);
    if (!ok) {
        LOGE("Could not start frame sink shm thread");
        goto error_unmap;
    }

    LOGI("Frame sink shm started: %s", sink->name);
    return true;

error_unmap:
    UnmapViewOfFile(addr);
    CloseHandle(mapping);
    sink->addr = NULL;
    sink->mapping = NULL;
error_av_frame_free:
    av_frame_free(&sink->frame);
error_cond_destroy:
    sc_cond_destroy(&sink->cond);
error_mutex_destroy:
    sc_mutex_destroy(&sink->mutex);
error_frame_buffer_destroy:
    sc_frame_buffer_destroy(&sink->fb);
    return false;
}

static void
sc_frame_sink_shm_close(struct sc_frame_sink_shm *sink) {
    sc_mutex_lock(&sink->mutex);
    sink->stopped = true;
    sc_cond_signal(&sink->cond);
    sc_mutex_unlock(&sink->mutex);

    sc_thread_join(&sink->thread, NULL);

    av_frame_free(&sink->frame);
    sc_cond_destroy(&sink->cond);
    sc_mutex_destroy(&sink->mutex);
    sc_frame_buffer_destroy(&sink->fb);

    UnmapViewOfFile(sink->addr);
    CloseHandle((HANDLE) sink->mapping);
    sink->addr = NULL;
    sink->mapping = NULL;
}

static bool
sc_frame_sink_shm_push(struct sc_frame_sink_shm *sink, const AVFrame *frame) {
    if (!sc_frame_buffer_push(&sink->fb, frame)) {
        return false;
    }

    sc_mutex_lock(&sink->mutex);
    sink->has_frame = true;
    sc_cond_signal(&sink->cond);
    sc_mutex_unlock(&sink->mutex);

    return true;
}

static bool
sc_frame_sink_shm_frame_sink_open(struct sc_frame_sink *frame_sink,
                                  const AVCodecContext *ctx,
                                  const struct sc_stream_session *session) {
    (void) session;
    struct sc_frame_sink_shm *sink = DOWNCAST(frame_sink);
    return sc_frame_sink_shm_open(sink, ctx);
}

static void
sc_frame_sink_shm_frame_sink_close(struct sc_frame_sink *frame_sink) {
    struct sc_frame_sink_shm *sink = DOWNCAST(frame_sink);
    sc_frame_sink_shm_close(sink);
}

static enum sc_sink_result
sc_frame_sink_shm_frame_sink_push(struct sc_frame_sink *frame_sink,
                                  const AVFrame *frame) {
    struct sc_frame_sink_shm *sink = DOWNCAST(frame_sink);
    return sc_frame_sink_shm_push(sink, frame) ? SC_SINK_OK : SC_SINK_KO;
}

bool
sc_frame_sink_shm_init(struct sc_frame_sink_shm *sink, const char *name) {
    sink->name = strdup(name);
    if (!sink->name) {
        LOG_OOM();
        return false;
    }

    static const struct sc_frame_sink_ops ops = {
        .open = sc_frame_sink_shm_frame_sink_open,
        .close = sc_frame_sink_shm_frame_sink_close,
        .push = sc_frame_sink_shm_frame_sink_push,
    };

    sink->frame_sink.ops = &ops;
    sink->mapping = NULL;
    sink->addr = NULL;
    sink->mapping_size = 0;
    return true;
}

void
sc_frame_sink_shm_destroy(struct sc_frame_sink_shm *sink) {
    free(sink->name);
}
