"""pat-fleet-healer - node-local self-healing agent (ADR-037).

Modular package (rev 541 - two false reports on CM5 (IRIV) and flow-only nodes: the dropler
check now also counts the CM5's on-board RS485 ports (/dev/ttyACM*), and the VEGAMET loop check is
silent when the radar worker is disabled (a flow-only node has no controller); nothing else changed;
rev 535 - documentation caught up with the code: the self-update
event codes are in the manifest at last (they are written by the shell script, so they
were never decodable), d.build is described on the heartbeat, --build is in the help,
and the stale "keep previous for rollback" comment is gone;
rev 534 - the rollback target must come from the SIGNED GIT CHANNEL:
a site hand-fix is left running but never laundered into .good, and provenance is
tracked by the sha256 of each artifact the updater installed (Carey's rule);
rev 533 - the update fallback is now the last artifact that PROVED
itself on the node, not merely the previous one: a build is promoted to .good only
after it completes a real tick, so a bad build can never become the thing you roll
back TO (Carey's design);
rev 532 - build identity is now STAMPED at build time (commit +
timestamp + dirty flag, surfaced by `--build` and carried on the heartbeat) so a node
can say WHICH artifact it runs, not just which version number someone typed; and the
self-updater finally ROLLS BACK - .prev was saved since v520 but never restored;
rev 531 - the publisher can speak TLS: optional MQTT_CA /
MQTT_CERT / MQTT_PRIVATE_KEY, the SAME key names the station workers use, because
on a station the healer reads the workers' .env. Before this the healer could not do
TLS, so moving MQTT_PORT to 8883 for the workers would have killed healer telemetry
fleet-wide - the deadlock that blocked the whole cert rollout. Verification is strict
and there is no plaintext fallback; with no CA configured the behaviour is identical
to rev 530;
rev 530 - the publisher can authenticate: optional MQTT_USERNAME/
MQTT_PASSWORD in the CONNECT packet, so the healer survives the broker dropping
allow_anonymous. It cannot use TLS (raw socket, no ssl), so user/pass is its ONLY
auth path; with no credentials set the CONNECT is byte-identical to rev 529;
rev 529 - MQTT_PORT default 8883 -> 1883 and PROBE_CENTRE now
derives from MQTT_HOST:MQTT_PORT (overridable from .env), because the fleet left
the public NAT for the overlay broker 10.0.4.80 on 2026-09-21 and the old defaults
would have sent any node lacking an MQTT_PORT line - the 6 PISN signs - back to
the retired public endpoint, and pinned a false centre-unreachable everywhere;
rev 525 - probe also records relay/overlay health, whether the
CENTRE was reachable while the internet was fine, node uptime (reboot vs outage),
jitter/loss, clock sync, disk and memory;
rev 524 - phase-1 network probe: outage duration + a
carrier-vs-cabinet discriminator that needs no router credentials;
rev 523 - self-update works on both fleet OS generations, and an
unwritable state dir can no longer silence remediation; rev 522 - multi-brand camera
repair + verified H.264 enforcement; rev 521 - uplink-aware IRIV Quectel EC25 4G
recovery; rev 520 - structured events for AI diagnosis). Deployed as a single zipapp
artifact (healer.pyz) and driven by a systemd oneshot timer (~60s). Detect +
remediate in-node faults with graduated, least-invasive-first remediation under hard
guardrails. Runs on RPi5+Robustel AND IRIV(CM4/CM5)+EC25 nodes (pisn signage now,
Sensor P2 later); identity-less infra nodes run infra healers (4G/disk/beszel).

SAFETY INVARIANTS (do not weaken - enforced across healers):
  - NEVER touches netbird (no netbird in any remediation path).
  - NEVER reboots the node (self-preservation): escalate, do not reboot.
    (ec25 4G recovery resets the MODEM via mmcli, not the node -> invariant holds.)
  - Startup grace + per-healer rate-limit -> escalate (a recoverable glitch must
    not become a restart-loop; a genuine hardware fault must reach a human).
  - Backup before any .env edit. Identity-gate to own DEVICE_ID.
  - HEALER_DRY_RUN=1 -> log intended actions, change nothing.

Architecture:
  config.Config        - all tunables + .env loading (one place)
  core/*               - side-effect chokepoints (shell, systemd, net, journal,
                         state, escalate, log) - each a single concern
  context.Context      - config + injected services (DI -> healers are unit-testable
                         with stubs, no global monkeypatching)
  healers/*            - one module per failure-family; Healer.run(ctx)
  healers/registry.py  - ordered registry (dependency-first run order)
  runner.run()         - the engine: build ctx, run registry, per-healer isolation
"""
__version__ = "541"
