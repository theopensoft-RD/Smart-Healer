"""E5 - SmartPlant IRIV edge boards (plant cabinets + the outside vibration-monitor boards): a unit of the edge
software that systemd has GIVEN UP on -> reset-failed + restart (L1), rate-limited, crash-loop -> escalate.

Strict no-op on the water fleet: nothing runs unless the anchor unit `smartplant-edge` exists AND is enabled. On a
node without it the whole healer is one `systemctl list-unit-files` call per tick - no state read, no event.

The units (repo SmartPlant-IRIV-Edge, systemd/): smartplant-edge (the agent: vibration + DI/DO machine control,
Restart=always, WatchdogSec=60, StartLimitBurst=10 in 300 s), smartplant-console (technician web UI),
smartplant-oled (QR on the board display), mosquitto (the cabinet's own broker, bridged to the central one). A unit
that is not enabled is off on purpose and never touched (same rule as the station liveness healer since v540).

Three deliberate differences from the station liveness healer, all from the edge repo's own rules:
  - only FAILED is repaired. INACTIVE means somebody stopped it: the edge README's hardware test procedure is
    `systemctl stop smartplant-edge`, then run the agent by hand ("two agents fight for the GPIO"), so starting a
    stopped agent could put a second process on the DO lines that start and stop motors. A stopped unit is reported
    once, after two ticks (edge.svc-stopped), and left alone. smartplant-recover.timer (root, every 10 min) follows
    the same rule: it only touches units that are `failed`.
  - ACTIVATING (systemd's own Restart= wait) is systemd's job, not ours: restarting it would reset the start limit
    the unit file sets to keep a looping agent from hammering the DO outputs.
  - a failed smartplant-edge is not restarted while an `edge.agent` process is running outside the unit (a
    technician running the agent by hand after the unit failed).
The crash-loop escalation goes out once per quota window, not every tick (the v538 lesson from camera verdicts).
smartplant-recover.timer keeps running beside this; the healer adds the coded events and the escalation."""
import time
from .base import Healer

_S = "edge-services"
ANCHOR = "smartplant-edge"
SERVICES = ("smartplant-edge", "smartplant-console", "smartplant-oled", "mosquitto")
# systemd is moving the unit itself (Restart= wait, start/stop job in progress): never interfere
_TRANSITIONAL = ("activating", "deactivating", "reloading", "refreshing")
# a process that, running outside its unit, means "a person is running this by hand right now". The bracket keeps
# pgrep -f from matching the /bin/sh that runs it (its own command line holds the pattern text, not the match).
_BY_HAND = {"smartplant-edge": "[e]dge[.]agent"}


def edge_present(ctx):
    """True only on a board that runs the SmartPlant edge software. The FIRST probe is the existence check, so a
    water-fleet node costs exactly one systemctl call and nothing else."""
    return ctx.unit_exists(ANCHOR) and ctx.svc_enabled(ANCHOR)


class EdgeServicesHealer(Healer):
    name = "edge-liveness"
    requires_identity = False        # edge boards have no DEVICE_ID (their name is cabinet_id, see config.node_id)

    def run(self, ctx):
        if not edge_present(ctx):
            return
        st = ctx.state_load(_S) or {}
        seen = dict(st.get("units") or {})            # svc -> {"v": "stopped"|"crash-loop", "t": ts}
        now = time.time()
        for svc in SERVICES:
            if not ctx.svc_enabled(svc):
                seen.pop(svc, None)
                continue                                # off on purpose on this board
            state = ctx.svc_state(svc)
            if state == "active":
                was = (seen.pop(svc, None) or {}).get("v")
                if was in ("stopped", "crash-loop"):
                    ctx.event("edge.svc-ok", svc=svc, was=was)
                continue
            if state in _TRANSITIONAL or state not in ("failed", "inactive"):
                continue                                # systemd is on it, or the probe failed: never act blind
            if ctx.svc_age(svc) < ctx.grace_s:
                continue                                # startup grace
            if state == "inactive":
                # stopped by a person: report on the 2nd consecutive tick (a deploy's restart can be caught
                # stopped for one tick), once, and never start it
                v = (seen.get(svc) or {}).get("v")
                if v == "stop-seen":
                    seen[svc] = {"v": "stopped", "t": now}
                    ctx.event("edge.svc-stopped", svc=svc)
                elif v != "stopped":
                    seen[svc] = {"v": "stop-seen", "t": now}
                continue
            if self._by_hand(ctx, svc):
                continue                                # the agent is running by hand: a second one would fight it
            name = self.name + ":" + svc
            if not ctx.rate_ok(name):
                last = seen.get(svc) or {}
                if last.get("v") != "crash-loop" or now - float(last.get("t", 0)) >= ctx.cfg.rate_win:
                    seen[svc] = {"v": "crash-loop", "t": now}
                    ctx.escalate(name, "svc-crash-loop", {"svc": svc})
                continue
            ctx.rate_hit(name)
            ctx.event("edge.svc-restarted", svc=svc, was=state)
            if not ctx.restart(svc):
                ctx.escalate(name, "svc-restart-failed", {"svc": svc})
        if seen != (st.get("units") or {}):
            st["units"] = seen
            ctx.state_save(_S, st)

    # --- probes (instance methods -> stubbable) ---
    def _by_hand(self, ctx, svc):
        """True when the unit's program runs outside the (failed, hence empty) unit. pgrep: rc 0 = found,
        1 = none; anything else is a probe we cannot read -> True (do not start a possible second agent;
        smartplant-recover.timer stays the backstop)."""
        pat = _BY_HAND.get(svc)
        if not pat:
            return False
        rc, _, _ = ctx.sh("pgrep -f '%s'" % pat, timeout=5)
        return rc != 1
