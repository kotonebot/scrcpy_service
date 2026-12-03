#include "control_bridge.h"

#include <assert.h>
#include <inttypes.h>
#include <stdlib.h>
#include <string.h>

#include "util/binary.h"
#include "util/log.h"

// The bridge speaks the native scrcpy control protocol used between the
// scrcpy client and server (big-endian, type byte followed by a payload).
// Only the message types actually used by kotonebot are accepted.

static bool
sc_control_bridge_is_stopped(struct sc_control_bridge *bridge) {
    sc_mutex_lock(&bridge->mutex);
    bool stopped = bridge->stopped;
    sc_mutex_unlock(&bridge->mutex);
    return stopped;
}

static void
sc_control_bridge_set_server_socket(struct sc_control_bridge *bridge,
                                    sc_socket socket) {
    sc_mutex_lock(&bridge->mutex);
    bridge->server_socket = socket;
    sc_mutex_unlock(&bridge->mutex);
}

static void
sc_control_bridge_set_client_socket(struct sc_control_bridge *bridge,
                                    sc_socket socket) {
    sc_mutex_lock(&bridge->mutex);
    bridge->client_socket = socket;
    sc_mutex_unlock(&bridge->mutex);
}

static bool
sc_control_bridge_recv_all(sc_socket socket, void *buf, size_t len) {
    ssize_t r = net_recv_all(socket, buf, len);
    return (size_t) r == len;
}

static bool
sc_control_bridge_push_msg(struct sc_control_bridge *bridge,
                           struct sc_control_msg *msg) {
    bool ok = sc_controller_push_msg(bridge->controller, msg);
    if (!ok) {
        sc_control_msg_destroy(msg);
    }
    return ok;
}

static bool
sc_control_bridge_read_position(sc_socket socket, struct sc_position *pos) {
    uint8_t buf[12];
    bool ok = sc_control_bridge_recv_all(socket, buf, sizeof(buf));
    if (!ok) {
        return false;
    }
    pos->point.x = (int32_t) sc_read32be(&buf[0]);
    pos->point.y = (int32_t) sc_read32be(&buf[4]);
    pos->screen_size.width = sc_read16be(&buf[8]);
    pos->screen_size.height = sc_read16be(&buf[10]);
    return true;
}

static bool
sc_control_bridge_validate_position(const struct sc_position *pos) {
    if (!pos->screen_size.width || !pos->screen_size.height) {
        LOGW("Control bridge event ignored: invalid screen size");
        return false;
    }
    return true;
}

static bool
sc_control_bridge_handle_touch(struct sc_control_bridge *bridge,
                               sc_socket socket) {
    uint8_t head[9];
    bool ok = sc_control_bridge_recv_all(socket, head, sizeof(head));
    if (!ok) {
        return false;
    }

    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT;
    msg.inject_touch_event.action = (enum android_motionevent_action) head[0];
    msg.inject_touch_event.pointer_id = sc_read64be(&head[1]);

    if (!sc_control_bridge_read_position(socket,
                                         &msg.inject_touch_event.position)) {
        return false;
    }
    if (!sc_control_bridge_validate_position(&msg.inject_touch_event.position)) {
        return true;
    }

    uint8_t tail[10];  // pressure(2) + action_button(4) + buttons(4)
    ok = sc_control_bridge_recv_all(socket, tail, sizeof(tail));
    if (!ok) {
        return false;
    }
    uint16_t pressure = sc_read16be(&tail[0]);
    msg.inject_touch_event.pressure = (float) pressure / 0xffff;
    msg.inject_touch_event.action_button =
        (enum android_motionevent_buttons) sc_read32be(&tail[2]);
    msg.inject_touch_event.buttons =
        (enum android_motionevent_buttons) sc_read32be(&tail[6]);

    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_scroll(struct sc_control_bridge *bridge,
                                sc_socket socket) {
    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_INJECT_SCROLL_EVENT;
    if (!sc_control_bridge_read_position(socket,
                                         &msg.inject_scroll_event.position)) {
        return false;
    }
    if (!sc_control_bridge_validate_position(&msg.inject_scroll_event.position)) {
        return true;
    }

    uint8_t tail[8];
    bool ok = sc_control_bridge_recv_all(socket, tail, sizeof(tail));
    if (!ok) {
        return false;
    }
    int16_t hscroll = (int16_t) sc_read16be(&tail[0]);
    int16_t vscroll = (int16_t) sc_read16be(&tail[2]);
    // The wire encoding matches sc_float_to_i16fp(v / 16): positive values
    // saturate at 0x7fff, negative values at -0x8000.
    msg.inject_scroll_event.hscroll =
        hscroll < 0 ? (float) hscroll / 0x8000 * 16
                    : (float) hscroll / 0x7fff * 16;
    msg.inject_scroll_event.vscroll =
        vscroll < 0 ? (float) vscroll / 0x8000 * 16
                    : (float) vscroll / 0x7fff * 16;
    msg.inject_scroll_event.buttons =
        (enum android_motionevent_buttons) sc_read32be(&tail[4]);

    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_keycode(struct sc_control_bridge *bridge,
                                 sc_socket socket) {
    uint8_t buf[13];
    bool ok = sc_control_bridge_recv_all(socket, buf, sizeof(buf));
    if (!ok) {
        return false;
    }

    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_INJECT_KEYCODE;
    msg.inject_keycode.action = (enum android_keyevent_action) buf[0];
    msg.inject_keycode.keycode =
        (enum android_keycode) sc_read32be(&buf[1]);
    msg.inject_keycode.repeat = sc_read32be(&buf[5]);
    msg.inject_keycode.metastate =
        (enum android_metastate) sc_read32be(&buf[9]);

    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_text(struct sc_control_bridge *bridge,
                              sc_socket socket) {
    uint8_t len_buf[4];
    bool ok = sc_control_bridge_recv_all(socket, len_buf, sizeof(len_buf));
    if (!ok) {
        return false;
    }

    uint32_t len = sc_read32be(len_buf);
    if (!len || len > SC_CONTROL_MSG_INJECT_TEXT_MAX_LENGTH) {
        LOGW("Control bridge text ignored: invalid length %u", len);
        return true;
    }

    char *text = malloc((size_t) len + 1);
    if (!text) {
        LOG_OOM();
        return false;
    }

    ok = sc_control_bridge_recv_all(socket, text, len);
    if (!ok) {
        free(text);
        return false;
    }
    text[len] = '\0';

    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_INJECT_TEXT;
    msg.inject_text.text = text;
    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_start_app(struct sc_control_bridge *bridge,
                                   sc_socket socket) {
    uint8_t len_buf[1];
    bool ok = sc_control_bridge_recv_all(socket, len_buf, sizeof(len_buf));
    if (!ok) {
        return false;
    }

    uint8_t len = len_buf[0];
    if (!len || len > 255) {
        LOGW("Control bridge start-app ignored: invalid length %u", len);
        return true;
    }

    char *name = malloc((size_t) len + 1);
    if (!name) {
        LOG_OOM();
        return false;
    }

    ok = sc_control_bridge_recv_all(socket, name, len);
    if (!ok) {
        free(name);
        return false;
    }
    name[len] = '\0';

    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_START_APP;
    msg.start_app.name = name;
    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_client(struct sc_control_bridge *bridge,
                                sc_socket socket) {
    for (;;) {
        if (sc_control_bridge_is_stopped(bridge)) {
            return true;
        }

        uint8_t raw_type;
        bool ok = sc_control_bridge_recv_all(socket, &raw_type, 1);
        if (!ok) {
            return false;
        }

        enum sc_control_msg_type type = (enum sc_control_msg_type) raw_type;
        switch (type) {
            case SC_CONTROL_MSG_TYPE_INJECT_KEYCODE:
                ok = sc_control_bridge_handle_keycode(bridge, socket);
                break;
            case SC_CONTROL_MSG_TYPE_INJECT_TEXT:
                ok = sc_control_bridge_handle_text(bridge, socket);
                break;
            case SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT:
                ok = sc_control_bridge_handle_touch(bridge, socket);
                break;
            case SC_CONTROL_MSG_TYPE_INJECT_SCROLL_EVENT:
                ok = sc_control_bridge_handle_scroll(bridge, socket);
                break;
            case SC_CONTROL_MSG_TYPE_START_APP:
                ok = sc_control_bridge_handle_start_app(bridge, socket);
                break;
            default:
                LOGW("Control bridge: unsupported message type %u", raw_type);
                ok = false;
                break;
        }

        if (!ok) {
            return false;
        }
    }
}

static int
run_control_bridge(void *data) {
    struct sc_control_bridge *bridge = data;

    sc_socket server_socket = net_socket();
    if (server_socket == SC_SOCKET_NONE) {
        return 1;
    }

    bool ok = net_listen(server_socket, IPV4_LOCALHOST, bridge->port, 1);
    if (!ok) {
        net_close(server_socket);
        return 1;
    }

    sc_control_bridge_set_server_socket(bridge, server_socket);
    LOGI("Control bridge listening on 127.0.0.1:%" PRIu16, bridge->port);

    while (!sc_control_bridge_is_stopped(bridge)) {
        sc_socket client_socket = net_accept(server_socket);
        if (client_socket == SC_SOCKET_NONE) {
            if (sc_control_bridge_is_stopped(bridge)) {
                break;
            }
            continue;
        }

        sc_control_bridge_set_client_socket(bridge, client_socket);
        LOGI("Control bridge client connected");

        (void) net_set_tcp_nodelay(client_socket, true);
        (void) sc_control_bridge_handle_client(bridge, client_socket);

        net_close(client_socket);
        sc_control_bridge_set_client_socket(bridge, SC_SOCKET_NONE);
        LOGI("Control bridge client disconnected");
    }

    net_close(server_socket);
    sc_control_bridge_set_server_socket(bridge, SC_SOCKET_NONE);
    LOGD("Control bridge stopped");
    return 0;
}

bool
sc_control_bridge_init(struct sc_control_bridge *bridge,
                       struct sc_controller *controller, uint16_t port) {
    assert(controller);
    assert(port);
    bridge->controller = controller;
    bridge->port = port;
    bridge->server_socket = SC_SOCKET_NONE;
    bridge->client_socket = SC_SOCKET_NONE;
    bridge->stopped = false;
    return sc_mutex_init(&bridge->mutex);
}

bool
sc_control_bridge_start(struct sc_control_bridge *bridge) {
    return sc_thread_create(&bridge->thread, run_control_bridge,
                            "scrcpy-ctl-bridge", bridge);
}

void
sc_control_bridge_stop(struct sc_control_bridge *bridge) {
    sc_socket server_socket;
    sc_socket client_socket;

    sc_mutex_lock(&bridge->mutex);
    bridge->stopped = true;
    server_socket = bridge->server_socket;
    client_socket = bridge->client_socket;
    sc_mutex_unlock(&bridge->mutex);

    if (client_socket != SC_SOCKET_NONE) {
        net_interrupt(client_socket);
    }
    if (server_socket != SC_SOCKET_NONE) {
        net_interrupt(server_socket);
    }
}

void
sc_control_bridge_join(struct sc_control_bridge *bridge) {
    sc_thread_join(&bridge->thread, NULL);
}

void
sc_control_bridge_destroy(struct sc_control_bridge *bridge) {
    sc_mutex_destroy(&bridge->mutex);
}
