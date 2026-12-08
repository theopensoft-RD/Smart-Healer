"""E6 - SmartPlant IRIV edge boards: is the cabinet broker's bridge to the central broker connected? REPORT ONLY,
on transition (edge.bridge-down / edge.bridge-up), like the VEGAMET loop verdicts.

No-op on the water fleet: the same anchor check as the edge liveness healer (smartplant-edge exists and is
enabled), one systemctl call, nothing else.

How the state is read: mosquitto publishes every bridge's state on its OWN broker as the RETAINED topic
$SYS/broker/connection/<remote_clientid>/state, "1" connected / "0" not. Checked in mosquitto 2.0.11 (Debian 12):
bridge__on_connect() queues "1" locally with retain even under `notifications_local_only true` (the edge's setting),
the bridge's will "0" (retain) is published locally by context__send_will() when the connection is lost, and an
initial "0" is queued at start-up. The edge agent reads the same topic for its own screen (edge/telemetry.py).
So one `mosquitto_sub -C 1` on the loopback listener (anonymous by design there) returns the current state at
once, read-only. Rejected:
  - the journal: Debian's mosquitto.conf sets `log_dest file /var/log/mosquitto/mosquitto.log`, so the bridge
    lines are not in journald, and the edge repo already found a log-reading check wrong (tools/apply_uplink.py);
  - the socket table: the uplink host/port live in /etc/mosquitto/conf.d/uplink.conf (0640 root) and naming
    mosquitto's sockets needs `ss -p` as root.
mosquitto-clients is in the edge install.sh package list. If mosquitto_sub is missing, no bridge is configured
(uplink not enabled), or mosquitto itself is down (the liveness healer's case), the verdict is "unknown" and
nothing is said. Cost on an edge board: one loopback MQTT connection per tick, i.e. two `connection_messages`
lines per minute in mosquitto.log (client id pat-healer-probe, so they are recognisable).

Why no restart of mosquitto, even after a long outage: the bridge already retries by itself (restart_timeout 10 120
in edge/uplink.py), and a restart reconnects exactly the way that retry does. What keeps a bridge down for long is
the 4G/WAN, the central broker, or this cabinet's credentials (expired or revoked certificate, ACL, password) -
none of which a restart changes. And a mosquitto restart drops the cabinet's LOCAL broker, which is the only path
between the technician console and the agent: precisely the path that must keep working while the uplink is down.
So a long outage is reported once more, as an error for a human (edge.bridge-down-long), and nothing is restarted."""
import re
import time
from .base import Healer
from .edge_services import edge_present

_S = "edge-broker"
PROBE = ("mosquitto_sub -h 127.0.0.1 -p 1883 -i pat-healer-probe "
         "-t '$SYS/broker/connection/+/state' -v -C 1 -W 3 2>/dev/null")
_LINE = re.compile(r"^\$SYS/broker/connection/([^/\s]+)/state\s+([01])$")


class EdgeBrokerHealer(Healer):
    name = "edge-broker"
    requires_identity = False

    def run(self, ctx):
        if not edge_present(ctx):
            return
        if not ctx.svc_active("mosquitto"):
            return                                      # no broker to ask; edge-liveness owns mosquitto itself
        got = self._bridge(ctx)
        if got is None:
            return                                      # no bridge configured, or unreadable: say nothing
        bridge, up = got
        st = ctx.state_load(_S) or {}
        now = time.time()
        if up:
            if st.get("v") == "down" and st.get("reported"):
                ctx.event("edge.bridge-up", bridge=bridge, down_s=int(now - float(st.get("since", now))))
            if st.get("v") != "up" or st.get("bridge") != bridge:
                ctx.state_save(_S, {"v": "up", "since": now, "bridge": bridge})
            return
        if st.get("v") != "down":
            st = {"v": "down", "since": now, "n": 0, "bridge": bridge}
        st["n"] = int(st.get("n", 0)) + 1
        if not st.get("reported"):
            if st["n"] >= ctx.cfg.edge_bridge_confirm:
                st["reported"] = True
                ctx.event("edge.bridge-down", bridge=bridge, ticks=st["n"], wan=self._wan(ctx))
        elif not st.get("long") and now - float(st.get("since", now)) >= ctx.cfg.edge_bridge_long_s:
            st["long"] = True
            ctx.event("edge.bridge-down-long", bridge=bridge, down_s=int(now - float(st["since"])), wan=self._wan(ctx))
        ctx.state_save(_S, st)

    # --- probes (instance methods -> stubbable) ---
    def _bridge(self, ctx):
        """(remote_clientid, connected) from the retained $SYS state, or None when there is nothing to read."""
        rc, out, _ = ctx.sh(PROBE, timeout=8)
        for ln in (out or "").splitlines():
            m = _LINE.match(ln.strip())
            if m:
                return m.group(1), m.group(2) == "1"
        return None

    def _wan(self, ctx):
        """Evidence for the reader: did the internet answer at the moment of the report? false = the board's
        uplink is down (not a bridge problem); true = the central broker is unreachable or refusing this cabinet."""
        return bool(ctx.tcp_up("8.8.8.8", 53, 3) or ctx.tcp_up("1.1.1.1", 53, 3))
