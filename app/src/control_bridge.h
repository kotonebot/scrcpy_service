#ifndef SC_CONTROL_BRIDGE_H
#define SC_CONTROL_BRIDGE_H

#include "common.h"

#include <stdbool.h>
#include <stdint.h>

#include "controller.h"
#include "util/net.h"
#include "util/thread.h"

struct sc_control_bridge {
    struct sc_controller *controller; // not owned
    uint16_t port;

    sc_thread thread;
    sc_socket server_socket;
    sc_socket client_socket;

    sc_mutex mutex;
    bool stopped;
};

bool
sc_control_bridge_init(struct sc_control_bridge *bridge,
                       struct sc_controller *controller, uint16_t port);

bool
sc_control_bridge_start(struct sc_control_bridge *bridge);

void
sc_control_bridge_stop(struct sc_control_bridge *bridge);

void
sc_control_bridge_join(struct sc_control_bridge *bridge);

void
sc_control_bridge_destroy(struct sc_control_bridge *bridge);

#endif
