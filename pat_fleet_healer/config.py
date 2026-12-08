"""Configuration + .env loading. Every tunable lives here (one place), each
env-overridable for tests and per-node tuning. Pass `overrides` (a dict) to
construct a Config without touching os.environ - used by the test suite."""
import os
import re
import socket

# The SmartPlant IRIV edge board's own config (repo SmartPlant-IRIV-Edge, install.sh). Its top-level
# `cabinet_id:` is the board name (e.g. SP1-WP-01). Absent on every water-fleet node.
EDGE_CONFIG = "/var/lib/smartplant-edge/cabinet.yaml"
# The name becomes an MQTT topic level (fleet/events/<node_id>, or the {node} of HEALER_EVENTS_TOPIC) and
# the `n` of every event, so only a plain token is accepted: no '/', '+', '#', spaces or quotes. Anything
# else falls back to the hostname.
_EDGE_BOARD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# The topic notable events are pushed to (core/events.py). HEALER_EVENTS_TOPIC overrides it; `{node}`
# is replaced by node_id. Unset = this default, the topic every node has always published to. A board
# whose local broker forwards only an explicit list of topics (a SmartPlant edge board's bridge) sets
# a topic on that list instead.
EVENTS_TOPIC_DEFAULT = "fleet/events/{node}"
EVENTS_TOPIC_MAX = 128          # characters of the template, before {node} is filled in


def check_events_topic(tpl):
    """"" when `tpl` is a usable HEALER_EVENTS_TOPIC template, else a short reason.

    A publish topic must not carry the MQTT wildcards '+' / '#', must not have an empty level ('a//b',
    a trailing '/') or a leading '/', and must not start with '$' (reserved for the broker). The
    template must name the node with `{node}`, so two boards can never share one topic. Printable
    ASCII only, no spaces: an inline `# comment` on the .env line or a typo such as `{cabinet}` is
    caught here rather than published to a topic nobody reads."""
    if not tpl:
        return "empty"
    if len(tpl) > EVENTS_TOPIC_MAX:
        return "too-long"
    if "+" in tpl or "#" in tpl:
        return "wildcard"
    if "{node}" not in tpl:
        return "no-node"
    rest = tpl.replace("{node}", "")
    if any(not ("!" <= ch <= "~") for ch in rest) or "{" in rest or "}" in rest:
        return "bad-char"
    if tpl.startswith("/"):
        return "leading-slash"
    if "" in tpl.split("/"):
        return "empty-level"
    if tpl.startswith("$"):
        return "reserved"
    return ""


class Config:
    def __init__(self, env_path=None, overrides=None):
        o = overrides if overrides is not None else os.environ
        self.env_path = env_path or o.get("HEALER_ENV_PATH") or os.path.expanduser("~/.config/pat-smart/.env")
        self.env = self._load_env(self.env_path)

        # identity / targets
        self.device_id   = self.env.get("DEVICE_ID", "")       # SENSOR identity; gates sensor/stream healers (empty on signage)
        self.hostname    = socket.gethostname() or "unknown"
        # SmartPlant edge board name (cabinet_id in cabinet.yaml); "" on every node without that file. Only
        # used for node_id when there is no DEVICE_ID, so a water station's identity can never change.
        self.edge_config = o.get("HEALER_EDGE_CONFIG") or EDGE_CONFIG
        self.edge_board  = self._edge_board(self.edge_config)
        # radar.py reads env HOST (default .106) -> match it so we probe the RIGHT sensor IP
        self.modbus_host = self.env.get("HOST") or self.env.get("MODBUS_HOST") or "192.168.1.106"
        self.mqtt_host   = self.env.get("MQTT_HOST", "localhost")
        # Default 1883: since 2026-09-21 every node publishes to the OVERLAY broker
        # (10.0.4.80 over NetBird wt0), whose plain listener is 1883. Up to v528 the
        # default was 8883 because the PUBLIC NAT (mqtt.pattaya-smart-sanitary.com)
        # forwarded 8883 to that same plain listener and left 1883 closed; that
        # public path is being retired. A node whose .env has no MQTT_PORT line
        # (the 6 PISN signs until 2026-09-21) MUST land on the overlay port, not the
        # retired one. A bad value must not crash the tick.
        self.mqtt_port   = self._int(self.env.get("MQTT_PORT") or o.get("MQTT_PORT"), 1883)
        # Optional broker credentials. Empty = anonymous, byte-identical to pre-v530.
        # This is how the healer authenticates once the broker drops allow_anonymous.
        # It works on the PLAIN listener and needs no certificate, so it stays the
        # simplest path even now that v531 can also do TLS.
        # Never logged, never put in an event payload.
        self.mqtt_username = self.env.get("MQTT_USERNAME") or o.get("MQTT_USERNAME") or ""
        self.mqtt_password = self.env.get("MQTT_PASSWORD") or o.get("MQTT_PASSWORD") or ""
        # Mutual-TLS material (v531). SAME key names as the station workers, because on a
        # station the healer and the workers read the SAME ~/.config/pat-smart/.env -
        # one file, one switch, both flip together. Before v531 the healer could not do
        # TLS at all, so moving MQTT_PORT to 8883 for the workers killed healer telemetry
        # fleet-wide; that deadlock is what this removes.
        # TLS engages only when ALL THREE files are set AND exist - byte-for-byte the
        # same condition the workers use (PR #19: `all(certs) and all(exists)`), so on a
        # station the two clients flip together off the one shared .env. Do NOT relax
        # this to "CA alone -> server-auth TLS": the broker runs REQUIRE_CERTIFICATE=on
        # and would refuse a client with no certificate, so a lone CA file would take
        # the healer offline while the workers happily stayed plaintext - a silent
        # divergence visible only as a rising pfail. Half-provisioned stays plaintext.
        self.mqtt_ca   = self.env.get("MQTT_CA") or o.get("MQTT_CA") or ""
        self.mqtt_cert = self.env.get("MQTT_CERT") or o.get("MQTT_CERT") or ""
        self.mqtt_key  = self.env.get("MQTT_PRIVATE_KEY") or o.get("MQTT_PRIVATE_KEY") or ""
        _tls = (self.mqtt_ca, self.mqtt_cert, self.mqtt_key)
        if not (all(_tls) and all(os.path.exists(p) for p in _tls)):
            self.mqtt_ca = self.mqtt_cert = self.mqtt_key = ""
        # Topic template for the central event push; `{node}` = node_id. Unset or empty = the default,
        # byte-identical to every release before it existed. An invalid value is NOT used: the default is,
        # and runner reports it once (agent.events-topic-invalid) - a typo must never silence the push.
        self.events_topic_raw   = (self.env.get("HEALER_EVENTS_TOPIC") or o.get("HEALER_EVENTS_TOPIC") or "").strip()
        self.events_topic_error = check_events_topic(self.events_topic_raw) if self.events_topic_raw else ""
        self.events_topic       = (self.events_topic_raw if self.events_topic_raw and not self.events_topic_error
                                   else EVENTS_TOPIC_DEFAULT)
        # uplink class: robustel (RPi5+Robustel) | ec25 (IRIV internal Quectel EC25) | none ; "auto" = detect
        self.uplink      = (self.env.get("UPLINK") or o.get("UPLINK") or "auto").lower()

        # runtime
        self.dry_run = o.get("HEALER_DRY_RUN", "0") == "1"
        self.grace_s = int(o.get("HEALER_GRACE_S", "120"))      # don't act on a service younger than this

        # paths
        self.state_dir   = o.get("HEALER_STATE_DIR") or os.path.expanduser("~/.local/state/pat-smart")
        self.workers_dir = os.path.expanduser("~/.config/pat-smart/workers")
        self.log_dir     = self.env.get("LOG_DIR") or os.path.join(self.state_dir, "logs")

        # rate limiter
        self.rate_win = 1800        # window (s)
        self.rate_max = 3           # max remediations / window / healer -> else escalate

        # structured events
        self.heartbeat_s = int(o.get("HEALER_HEARTBEAT_S", "1800"))   # proof-of-life cadence (NOT every ~60s tick)

        # disk hygiene retention (opt-B DB-safety: data reaches central DB long before purge)
        self.log_retention_days = int(o.get("LOG_RETENTION_DAYS", "90"))
        self.bak_retention_days = int(o.get("BAK_RETENTION_DAYS", "30"))

        # F17 stream re-publish
        self.ams_down_confirm   = int(o.get("AMS_DOWN_CONFIRM", "2"))      # AMS:1935 unreachable >= K ticks = a real bounce
        self.republish_settle_s = int(o.get("REPUBLISH_SETTLE_S", "30"))  # let AMS settle before re-publishing
        self.republish_spread_s = int(o.get("REPUBLISH_SPREAD_S", "150")) # stagger window across the fleet

        # phase-1 network probe: outage duration + carrier-vs-onsite discriminator.
        # Transitions are recorded every tick; this is only the telemetry cadence.
        self.probe_sample_s = int(o.get("PROBE_SAMPLE_S", "300"))
        # TCP endpoint that stands for "the centre". ICMP is filtered inbound, so a
        # handshake is the only honest reachability test. Defaults to the broker the
        # node actually publishes to (MQTT_HOST:MQTT_PORT) so it can never drift from
        # the publish target again: up to v528 this hardcoded the retired public NAT
        # and read ONLY os.environ, so no .env edit could correct it and every node
        # would have pinned a false "centre unreachable" once that NAT closed. Now
        # overridable from .env or the environment; "host:port" or the probe is off.
        self.probe_centre = (self.env.get("PROBE_CENTRE") or o.get("PROBE_CENTRE")
                             or "%s:%d" % (self.mqtt_host, self.mqtt_port))

        # E1 stream socket wedge: bytes_acked must grow by at least WEDGE_MIN_BYTES over
        # WEDGE_WINDOW_S while the unit is active and AMS answers, else the socket is wedged.
        # A 2.5 Mbit/s encoder acks ~18 MB/min; the recorded trickle wedge acked ~5 KB/min.
        self.wedge_window_s  = int(o.get("WEDGE_WINDOW_S", "300"))
        self.wedge_min_bytes = int(o.get("WEDGE_MIN_BYTES", "100000"))
        # E2 MQTT channel: consecutive ticks with no ESTABLISHED broker socket before restarting
        self.mqtt_dead_ticks = int(o.get("MQTT_DEAD_TICKS", "5"))

        # uplink recovery (ec25/IRIV): EC25 has no external watchdog -> the healer resets the modem
        self.wan_down_confirm = int(o.get("WAN_DOWN_CONFIRM", "3"))   # consecutive WAN-down ticks before acting (verify-before-concluding)
        self.ec25_settle_s    = int(o.get("EC25_SETTLE_S", "45"))     # wait after modem reset before judging recovery (< ~60s tick)

        # SmartPlant edge: the cabinet broker's bridge to the central broker (healers/edge_broker.py, report only).
        # A drop is reported after EDGE_BRIDGE_CONFIRM consecutive ticks (a one-tick 4G blip is not news), and
        # once more, as an error for a human, when it has lasted EDGE_BRIDGE_LONG_S.
        self.edge_bridge_confirm = self._int(o.get("EDGE_BRIDGE_CONFIRM"), 2)
        self.edge_bridge_long_s  = self._int(o.get("EDGE_BRIDGE_LONG_S"), 1800)

    @staticmethod
    def _int(v, default):
        """Never let a malformed .env line crash the tick - fall back to default."""
        try:
            return int(str(v).strip())
        except Exception:
            return default

    @staticmethod
    def _load_env(path):
        d = {}
        try:
            for ln in open(path):
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                d[k] = v.strip().strip("'").strip('"')
        except Exception:
            pass
        return d

    @staticmethod
    def _edge_board(path):
        """`cabinet_id` from a SmartPlant edge board's cabinet.yaml, or "" (no file, unreadable, no such
        top-level key, or a value that is not a plain token). Never raises.

        Standard library only (no PyYAML on the signs' python 3.9): the one top-level scalar line is read,
        e.g. `cabinet_id: SP1-WP-01`, `cabinet_id: "SP1-WP-01"  # comment`. An indented `cabinet_id:` belongs
        to some other mapping and is ignored."""
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if not ln.startswith("cabinet_id:"):
                        continue
                    v = ln[len("cabinet_id:"):].strip()
                    if v[:1] in ("'", '"'):
                        q = v[0]
                        end = v.find(q, 1)
                        v = v[1:end] if end > 0 else ""
                    else:
                        v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
                    return v if _EDGE_BOARD.match(v) else ""
        except Exception:
            pass
        return ""

    @property
    def node_id(self):
        # telemetry identity for events/MQTT: sensor DEVICE_ID if present, else the SmartPlant edge board name
        # (cabinet_id), else hostname -> infra-only signage nodes (pisn, no sensor DEVICE_ID, no cabinet.yaml)
        # stay attributable as before (PTY-PISN00x)
        return self.device_id or self.edge_board or self.hostname

    def state_path(self, name):
        return os.path.join(self.state_dir, name)
