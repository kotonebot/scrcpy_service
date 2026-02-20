#ifndef SC_FRAME_SINK_SHM_H
#define SC_FRAME_SINK_SHM_H

#include "common.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include <libavutil/frame.h>

#include "frame_buffer.h"
#include "trait/frame_sink.h"
#include "util/thread.h"

struct sc_frame_sink_shm {
    struct sc_frame_sink frame_sink; // frame sink trait

    struct sc_frame_buffer fb;
    sc_thread thread;
    sc_mutex mutex;
    sc_cond cond;
    bool has_frame;
    bool stopped;

    AVFrame *frame;

    char *name;
    void *mapping;
    uint8_t *addr;
    size_t mapping_size;
    uint32_t width;
    uint32_t height;
    uint32_t slot_count;
    uint32_t slot_size;
    uint64_t frame_id;
};

bool
sc_frame_sink_shm_init(struct sc_frame_sink_shm *sink, const char *name);

void
sc_frame_sink_shm_destroy(struct sc_frame_sink_shm *sink);

#endif
