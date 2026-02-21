#include "control_bridge.h"

#include <assert.h>
#include <inttypes.h>
#include <stdlib.h>
#include <string.h>

#include "util/log.h"

enum sc_control_bridge_cmd {
    SC_CONTROL_BRIDGE_CMD_TOUCH = 1,
    SC_CONTROL_BRIDGE_CMD_KEYCODE = 2,
    SC_CONTROL_BRIDGE_CMD_TEXT = 3,
};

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
sc_control_bridge_handle_touch(struct sc_control_bridge *bridge,
                               sc_socket socket) {
    uint8_t buf[21];
    bool ok = sc_control_bridge_recv_all(socket, buf, sizeof(buf));
    if (!ok) {
        return false;
    }

    struct sc_control_msg msg;
    msg.type = SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT;
    msg.inject_touch_event.action = (enum android_motionevent_action) buf[0];
    msg.inject_touch_event.pointer_id = (uint64_t) buf[1]
                                      | ((uint64_t) buf[2] << 8)
                                      | ((uint64_t) buf[3] << 16)
                                      | ((uint64_t) buf[4] << 24)
                                      | ((uint64_t) buf[5] << 32)
                                      | ((uint64_t) buf[6] << 40)
                                      | ((uint64_t) buf[7] << 48)
                                      | ((uint64_t) buf[8] << 56);
    msg.inject_touch_event.position.point.x = (int32_t) ((uint32_t) buf[9]
                                      | ((uint32_t) buf[10] << 8)
                                      | ((uint32_t) buf[11] << 16)
                                      | ((uint32_t) buf[12] << 24));
    msg.inject_touch_event.position.point.y = (int32_t) ((uint32_t) buf[13]
                                      | ((uint32_t) buf[14] << 8)
                                      | ((uint32_t) buf[15] << 16)
                                      | ((uint32_t) buf[16] << 24));
    msg.inject_touch_event.position.screen_size.width =
        (uint16_t) ((uint16_t) buf[17] | ((uint16_t) buf[18] << 8));
    msg.inject_touch_event.position.screen_size.height =
        (uint16_t) ((uint16_t) buf[19] | ((uint16_t) buf[20] << 8));

    if (!msg.inject_touch_event.position.screen_size.width
            || !msg.inject_touch_event.position.screen_size.height) {
        LOGW("Control bridge touch ignored: invalid screen size");
        return true;
    }

    msg.inject_touch_event.action_button = 0;
    msg.inject_touch_event.buttons = 0;
    msg.inject_touch_event.pressure =
        msg.inject_touch_event.action == AMOTION_EVENT_ACTION_UP ? 0.f : 1.f;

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
    msg.inject_keycode.keycode = (enum android_keycode) ((uint32_t) buf[1]
                                          | ((uint32_t) buf[2] << 8)
                                          | ((uint32_t) buf[3] << 16)
                                          | ((uint32_t) buf[4] << 24));
    msg.inject_keycode.metastate = (enum android_metastate) ((uint32_t) buf[5]
                                          | ((uint32_t) buf[6] << 8)
                                          | ((uint32_t) buf[7] << 16)
                                          | ((uint32_t) buf[8] << 24));
    msg.inject_keycode.repeat = (uint32_t) buf[9]
                              | ((uint32_t) buf[10] << 8)
                              | ((uint32_t) buf[11] << 16)
                              | ((uint32_t) buf[12] << 24);

    sc_control_bridge_push_msg(bridge, &msg);
    return true;
}

static bool
sc_control_bridge_handle_text(struct sc_control_bridge *bridge,
                              sc_socket socket) {
    uint8_t len_buf[2];
    bool ok = sc_control_bridge_recv_all(socket, len_buf, sizeof(len_buf));
    if (!ok) {
        return false;
    }

    uint16_t len = (uint16_t) len_buf[0] | ((uint16_t) len_buf[1] << 8);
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
sc_control_bridge_handle_client(struct sc_control_bridge *bridge,
                                sc_socket socket) {
    for (;;) {
        if (sc_control_bridge_is_stopped(bridge)) {
            return true;
        }

        uint8_t cmd;
        bool ok = sc_control_bridge_recv_all(socket, &cmd, 1);
        if (!ok) {
            return false;
        }

        switch (cmd) {
            case SC_CONTROL_BRIDGE_CMD_TOUCH:
                ok = sc_control_bridge_handle_touch(bridge, socket);
                break;
            case SC_CONTROL_BRIDGE_CMD_KEYCODE:
                ok = sc_control_bridge_handle_keycode(bridge, socket);
                break;
            case SC_CONTROL_BRIDGE_CMD_TEXT:
                ok = sc_control_bridge_handle_text(bridge, socket);
                break;
            default:
                LOGW("Control bridge: unknown command %u", cmd);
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
