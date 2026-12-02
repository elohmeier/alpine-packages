#!/usr/bin/env python3
"""Bounded recovery of a hung Zigbee2MQTT on OpenRC.

On 2026-11-30 Zigbee2MQTT hung with its Node process alive at 100 % CPU:
supervise-daemon only respawns processes that exit, so the bridge stayed
offline for two days. This loop restarts the service when the bridge is
offline or stops answering health checks over MQTT.
"""
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import syslog
import time
import uuid

HEALTHY = "healthy"
# Reasons that count towards a restart. Everything else (broker down,
# service stopped, maintenance, grace) never restarts Zigbee2MQTT.
UNHEALTHY = {"bridge_offline", "health_check_timeout", "health_check_unhealthy"}


class Watch:
    def __init__(self, env=None):
        self.env = os.environ if env is None else env
        get = self.env.get
        self.root = Path(get("Z2M_WATCH_STATE_DIR", "/run/zigbee2mqtt-watch"))
        self.root.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.statefile = self.root / "state.json"
        self.metrics = self.root / "metrics"
        self.evidence = Path(get("Z2M_WATCH_EVIDENCE_DIR", "/var/log/zigbee2mqtt-recovery"))
        self.pause = Path(get("Z2M_WATCH_PAUSE", "/run/zigbee2mqtt-maintenance"))
        self.host = get("Z2M_WATCH_MQTT_HOST", "127.0.0.1")
        self.port = get("Z2M_WATCH_MQTT_PORT", "1883")
        self.topic = get("Z2M_WATCH_BASE_TOPIC", "zigbee2mqtt").rstrip("/")
        self.service = get("Z2M_WATCH_SERVICE", "zigbee2mqtt")
        self.pidfile = Path(get("Z2M_WATCH_PIDFILE", "/run/zigbee2mqtt.pid"))
        self.timeout = int(get("Z2M_WATCH_PROBE_TIMEOUT", "15"))
        self.threshold = int(get("Z2M_WATCH_THRESHOLD", "3"))
        self.grace = int(get("Z2M_WATCH_GRACE", "600"))
        self.backoff = int(get("Z2M_WATCH_RESTART_BACKOFF", "600"))
        self.window = int(get("Z2M_WATCH_RESTART_WINDOW", "3600"))
        self.max_restarts = int(get("Z2M_WATCH_MAX_RESTARTS", "3"))
        self.dry_run = get("Z2M_WATCH_DRY_RUN", "") not in ("", "0")
        try:
            self.state = json.loads(self.statefile.read_text())
        except (OSError, ValueError):
            self.state = {}
        # /run belongs to this boot, so monotonic timestamps stay valid; NTP
        # can jump wall time on a diskless Pi.
        if self.state.get("clock") != "monotonic":
            self.state = {"clock": "monotonic", "failures": 0, "attempts": [],
                          "last_attempt_mono": -self.backoff, "last_attempt": 0,
                          "pid": "", "grace_until": time.monotonic() + self.grace}
        syslog.openlog("zigbee2mqtt-watch", 0, syslog.LOG_DAEMON)

    def log(self, message, priority=syslog.LOG_INFO):
        print(dt.datetime.now(dt.timezone.utc).isoformat() + " " + message, file=sys.stderr, flush=True)
        # Syslog reaches VictoriaLogs through vector; the service log does not.
        syslog.syslog(priority, message)

    def run(self, command, timeout=15):
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)

    def mqtt(self):
        return ["-h", self.host, "-p", self.port, "-i", "zigbee2mqtt-watch-" + uuid.uuid4().hex[:8]]

    def service_started(self):
        return self.run(["rc-service", self.service, "status"]).returncode == 0

    def pid(self):
        """PID of the Zigbee2MQTT process itself.

        With supervise-daemon the pidfile holds the supervisor; the Node
        process is its child, and a crash respawns it under a new PID.
        """
        try:
            pid = self.pidfile.read_text().strip()
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        except OSError:
            return ""
        return children[0] if children else pid

    def bridge_state(self):
        """Retained bridge state, or None when the broker is unreachable."""
        result = self.run(["mosquitto_sub", *self.mqtt(), "-C", "1", "-W", "5",
                           "-t", self.topic + "/bridge/state"], timeout=10)
        if result.returncode not in (0, 27):  # 27: -W timeout, no retained message
            return None
        line = result.stdout.strip()
        try:
            return json.loads(line).get("state", "")
        except (ValueError, AttributeError):
            return line  # Zigbee2MQTT 1.x published a bare string

    def health_check(self):
        transaction = uuid.uuid4().hex
        sub = subprocess.Popen(["mosquitto_sub", *self.mqtt(), "-W", str(self.timeout),
                                "-t", self.topic + "/bridge/response/health_check"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            time.sleep(1)  # let the subscription settle before asking
            self.run(["mosquitto_pub", *self.mqtt(), "-t", self.topic + "/bridge/request/health_check",
                      "-m", json.dumps({"transaction": transaction})], timeout=10)
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                ready, _, _ = select.select([sub.stdout], [], [], deadline - time.monotonic())
                if not ready:
                    break
                line = sub.stdout.readline()
                if not line:
                    break
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if response.get("transaction") != transaction:
                    continue
                healthy = response.get("status") == "ok" and (response.get("data") or {}).get("healthy")
                return HEALTHY if healthy else "health_check_unhealthy"
            return "health_check_timeout"
        finally:
            sub.kill()
            sub.wait()

    def probe(self):
        state = self.bridge_state()
        if state is None:
            return "broker_unreachable"
        if state == "offline":
            return "bridge_offline"
        return self.health_check()

    def capture(self, reason):
        """Keep the last three snapshots of a failure for root-cause analysis."""
        pid = self.pid()
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        sections = {"reason": reason, "pid": pid}
        commands = {
            "ps": ["ps", "-o", "pid,etime,time,stat,rss,args"],
            "free": ["free", "-m"],
            "loadavg": ["cat", "/proc/loadavg"],
            "netstat": ["netstat", "-tnp"],
            "dmesg": ["sh", "-c", "dmesg | tail -n 50"],
            "syslog": ["sh", "-c", "grep -h -E 'zigbee2mqtt|mosquitto' /var/log/messages.0 "
                       "/var/log/messages 2>/dev/null | tail -n 200"],
        }
        if pid.isdigit():
            commands["status"] = ["cat", f"/proc/{pid}/status"]
            commands["wchan"] = ["cat", f"/proc/{pid}/wchan"]
            commands["threads"] = ["sh", "-c", f"for t in /proc/{pid}/task/*; do "
                                   "printf '%s %s ' \"${t##*/}\" \"$(cat $t/comm)\"; "
                                   "cut -d' ' -f3,14,15 $t/stat; done"]
            commands["fds"] = ["ls", "-l", f"/proc/{pid}/fd"]
        for name, command in commands.items():
            try:
                sections[name] = self.run(command, timeout=10).stdout[-20000:]
            except (subprocess.TimeoutExpired, OSError) as exc:
                sections[name] = "error: " + type(exc).__name__
        self.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self.evidence / f"{stamp}.json"
        target.write_text(json.dumps(sections, indent=1))
        os.chmod(target, 0o600)
        for old in sorted(self.evidence.glob("*.json"))[:-3]:
            old.unlink()
        return target

    def restart(self, reason):
        now = time.monotonic()
        self.state.update(last_attempt=time.time(), last_attempt_mono=now, failures=0,
                          grace_until=now + self.grace)
        self.state["attempts"].append(now)
        self.save(reason)
        if self.dry_run:
            self.log("dry run: would restart " + self.service + ": " + reason, syslog.LOG_WARNING)
            return
        try:
            self.log("evidence: " + str(self.capture(reason)))
        except Exception as exc:  # evidence must never block recovery
            self.log("evidence capture failed: " + type(exc).__name__)
        self.log("restarting " + self.service + ": " + reason, syslog.LOG_WARNING)
        try:
            result = self.run(["rc-service", self.service, "restart"], timeout=120)
            self.log("restart result=" + str(result.returncode))
        except (subprocess.TimeoutExpired, OSError) as exc:
            self.log("restart failed: " + type(exc).__name__, syslog.LOG_ERR)
        self.state["grace_until"] = time.monotonic() + self.grace

    def tick(self):
        now = time.monotonic()
        self.state["attempts"] = [t for t in self.state["attempts"] if now - t < self.window]
        reason = HEALTHY
        try:
            if self.pause.exists():
                reason = "maintenance"
            elif not self.service_started():
                # Stopped on purpose or crashed: OpenRC/supervise-daemon's job.
                reason = "service_not_started"
            else:
                pid = self.pid()
                if pid != self.state["pid"]:
                    self.state["pid"] = pid
                    self.state["grace_until"] = max(self.state["grace_until"], now + self.grace)
                if now < self.state["grace_until"]:
                    reason = "startup_grace"
                else:
                    reason = self.probe()
        except (subprocess.TimeoutExpired, OSError) as exc:
            reason = "probe_error_" + type(exc).__name__
        self.state["failures"] = self.state["failures"] + 1 if reason in UNHEALTHY else 0
        blocked = len(self.state["attempts"]) >= self.max_restarts
        if not blocked:
            self.state["blocked_logged"] = False
        if self.state["failures"] >= self.threshold:
            if blocked:
                if not self.state.get("blocked_logged"):
                    self.log(f"not restarting {self.service}: {len(self.state['attempts'])} "
                             f"restarts within {self.window}s", syslog.LOG_ERR)
                    self.state["blocked_logged"] = True
            elif now - self.state["last_attempt_mono"] >= self.backoff:
                self.restart(reason)
        self.save(reason)
        if reason != self.state.get("last_reason"):
            self.log("health=" + reason,
                     syslog.LOG_WARNING if reason not in (HEALTHY, "startup_grace") else syslog.LOG_INFO)
            self.state["last_reason"] = reason
            self.save(reason)
        return reason

    def save(self, reason):
        self.state["reason"] = reason
        temporary = self.statefile.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state))
        temporary.replace(self.statefile)
        values = {
            "healthy": int(reason == HEALTHY),
            "unhealthy": int(reason in UNHEALTHY),
            "consecutive_failures": self.state["failures"],
            "broker_unreachable": int(reason == "broker_unreachable"),
            "maintenance": int(reason == "maintenance"),
            "startup_grace": int(reason == "startup_grace"),
            "service_started": int(reason != "service_not_started"),
            "restart_attempts": len(self.state["attempts"]),
            "restart_blocked": int(len(self.state["attempts"]) >= self.max_restarts),
            "last_restart_unixtime": int(self.state["last_attempt"]),
            "last_check_unixtime": int(time.time()),
        }
        line = "zigbee2mqtt_watch " + ",".join(f"{k}={v}i" for k, v in values.items()) + "\n"
        temporary = self.metrics.with_suffix(".tmp")
        temporary.write_text(line)
        os.chmod(temporary, 0o644)
        temporary.replace(self.metrics)


def main():
    watch = Watch()
    if "--capture" in sys.argv:
        print(watch.capture("manual"))
        return
    with (watch.root / "instance.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("watchdog already running")
        while True:
            reason = watch.tick()
            if "--once" in sys.argv:
                print(reason)
                return
            time.sleep(int(watch.env.get("Z2M_WATCH_INTERVAL", "60")))


if __name__ == "__main__":
    main()
