#!/usr/bin/env python3
"""docker-portal — automated Prometheus metrics for Docker containers.

Frontend-driven scraping via /proxy/socket/{alias}/{container}/{port}:
opens a docker exec + python3 tunnel to any port inside any container,
so the frontend can fetch metrics (or any TCP service) on demand,
without any backend continuous scraping.

Discovers running containers through the Docker socket, scans each container's
published ports for a Prometheus /metrics endpoint, parses the Prometheus text
exposition format, keeps a rolling time series per (service, metric, label set)
and serves a web dashboard with per-service charts.

Zero dependencies: Python standard library only.

Run:
    python3 scout.py                      # directly on the Docker host
    docker compose up -d                  # with the included docker-compose.yml

Env:
    SCOUT_PORT             HTTP listen port (default 9099)
    SCOUT_INTERVAL         scrape interval in seconds (default 15)
    SCOUT_TIMEOUT          per-target scrape timeout in seconds (default 4)
    SCOUT_DATA_DIR         storage directory (default ./data)
    SCOUT_MAX_POINTS       points kept per series (default 720)
    SCOUT_RETENTION_HOURS  max age of kept points (default 24)
    SCOUT_STATIC_TARGETS   extra "host:port" targets, comma separated
    SCOUT_METRICS_PATH     metrics path (default /metrics)
    CRON_TIMEZONE          IANA timezone name for cron labels (preferred)
    CRON_TZ_OFFSET         legacy fixed hour offset when CRON_TIMEZONE is unset

Container targeting (automatic, no config needed):
    * every published port of every running container is probed on /metrics
    * label prometheus.io/port   -> scrape that port (published or host-net)
    * label prometheus.io/path   -> custom metrics path
    * label prometheus.io/scrape=false -> skip the container
    * label docker-portal.cron.schedule -> container started by cron schedule
"""

import html
import json
import os
import re
import subprocess
import threading
import time
import datetime
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from portal_web import resolve_web_endpoints
from portal_lifecycle import execute_lifecycle

try:
    import asyncio
    import websockets
    HAS_WEBSOCKETS = True
except ImportError:
    HAS_WEBSOCKETS = False


class ThreadingHTTPServerReuse(ThreadingHTTPServer):
    allow_reuse_address = True

# ---------------- cron scheduler ----------------
CRON_TIMEZONE_NAME = os.environ.get("CRON_TIMEZONE", "")
CRON_TIMEZONE = (ZoneInfo(CRON_TIMEZONE_NAME) if CRON_TIMEZONE_NAME else None)
CRON_TZ_OFFSET = int(os.environ.get("CRON_TZ_OFFSET", "5"))       # legacy fixed offset
CRON_CHECK_INTERVAL = int(os.environ.get("CRON_CHECK_INTERVAL", "60"))  # seconds between checks
_cron_last_fired = {}

# Last known uptime (seconds) per container, used to emit negative uptime
# when a container is stopped so the frontend can derive state from the metric sign.
_container_last_uptime = {}

def _parse_started_at(ts_str):
    """Parse Docker StartedAt RFC3339 to epoch seconds. Returns None on failure."""
    if not ts_str:
        return None
    try:
        ts_str = ts_str.rstrip("Z")
        if "." in ts_str:
            base, frac = ts_str.split(".", 1)
            frac = frac[:6]
            ts_str = base + "." + frac
        dt = datetime.datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None

def cron_field_matches(field, value, min_val, max_val):
    """Check if a single cron field matches a value. Supports *, */N, a-b, a-b/N, a,b,c."""
    if field == '*':
        return True
    parts = field.split('/')
    base = parts[0]
    step = int(parts[1]) if len(parts) > 1 else 1
    if base == '*':
        start, end = min_val, max_val
    elif '-' in base:
        a, b = base.split('-')
        start, end = int(a), int(b)
    elif ',' in base:
        return value in [int(x) for x in base.split(',')]
    else:
        start, end = int(base), int(base)
    if value < start or value > end:
        return False
    return (value - start) % step == 0

def cron_matches(expr, dt):
    """Check if a 5-field cron expression matches a datetime."""
    fields = expr.strip().split()
    if len(fields) != 5:
        return False
    min_f, hour_f, dom_f, month_f, dow_f = fields
    if not cron_field_matches(min_f, dt.minute, 0, 59):
        return False
    if not cron_field_matches(hour_f, dt.hour, 0, 23):
        return False
    if not cron_field_matches(dom_f, dt.day, 1, 31):
        return False
    if not cron_field_matches(month_f, dt.month, 1, 12):
        return False
    # dow: cron 0=Sunday, Python weekday() 0=Monday
    dow_cron = (dt.weekday() + 1) % 7  # 0=Sunday
    if not cron_field_matches(dow_f, dow_cron, 0, 6):
        return False
    return True

def cron_check_and_start(app):
    """Check all containers with cron schedules and start those due."""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_local = (now_utc.astimezone(CRON_TIMEZONE) if CRON_TIMEZONE else
                 now_utc.replace(tzinfo=None) + datetime.timedelta(hours=CRON_TZ_OFFSET))

    app.ensure_inventory(max_age=30)
    with app.lock:
        containers = list(app.containers)

    for c in containers:
        cron_expr = c.get("cron_schedule")
        if not cron_expr:
            continue
        if c.get("state") == "running":
            continue  # already running
        if not cron_matches(cron_expr, now_local):
            continue

        container_name = c.get("name", "")
        fire_key = (container_name, cron_expr, now_local.strftime("%Y-%m-%d %H:%M"))
        if _cron_last_fired.get(container_name) == fire_key:
            continue  # a short job must not restart repeatedly in one cron minute

        socket = c.get("docker_host", "unix:///var/run/docker.sock")
        cmd = ["docker"]
        if socket != "unix:///var/run/docker.sock":
            cmd += ["--host", socket]
        cmd += ["start", container_name]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if out.returncode == 0:
                _cron_last_fired[container_name] = fire_key
                print(f"cron: started container '{container_name}' (schedule: {cron_expr})", flush=True)
            else:
                print(f"cron: failed to start '{container_name}': {out.stderr.strip()}", flush=True)
        except Exception as e:
            print(f"cron: error starting '{container_name}': {e}", flush=True)

def cron_loop(app):
    """Background thread: check cron schedules every CRON_CHECK_INTERVAL seconds."""
    while not app.stop.is_set():
        try:
            cron_check_and_start(app)
        except Exception as e:
            print(f"cron loop error: {e}", flush=True)
        app.stop.wait(CRON_CHECK_INTERVAL)

# ---------------- configuration ----------------
LISTEN_PORT = int(os.environ.get("SCOUT_PORT", "9099"))
INTERVAL = float(os.environ.get("SCOUT_INTERVAL", "15"))
TIMEOUT = float(os.environ.get("SCOUT_TIMEOUT", "4"))
DATA_DIR = os.environ.get("SCOUT_DATA_DIR", "data")
MAX_POINTS = int(os.environ.get("SCOUT_MAX_POINTS", "720"))
RETENTION_SEC = float(os.environ.get("SCOUT_RETENTION_HOURS", "24")) * 3600.0
STATIC_TARGETS = [t.strip() for t in os.environ.get("SCOUT_STATIC_TARGETS", "").split(",") if t.strip()]
METRICS_PATH = os.environ.get("SCOUT_METRICS_PATH", "/metrics")
COMMON_PORTS = (9090, 9091, 9100, 9104, 9113, 9115, 9323, 8080, 8081, 3000,
                8761, 8787, 9119, 8000, 8008, 8082, 8083)

# Socket aliases from SCOUT_DOCKER_* env vars.
#   SCOUT_DOCKER_private=unix:///var/run/docker.sock
#   SCOUT_DOCKER_remote=tcp://docker-host:2375
# Each var's suffix (lowercased) becomes the alias name; value is the docker daemon URL.
SOCKET_ALIASES = {}       # alias -> docker_host URL
SOCKET_URL_TO_ALIAS = {}  # docker_host URL -> alias
DOCKER_HOSTS = []

for _key, _value in os.environ.items():
    if _key.startswith("SCOUT_DOCKER_") and _value.strip():
        _alias = _key[len("SCOUT_DOCKER_"):].lower()
        _url = _value.strip()
        SOCKET_ALIASES[_alias] = _url
        SOCKET_URL_TO_ALIAS[_url] = _alias
        DOCKER_HOSTS.append(_url)

# Fallback: if no SCOUT_DOCKER_* vars, use SCOUT_DOCKER_HOSTS or default
if not DOCKER_HOSTS:
    _legacy = [h.strip() for h in os.environ.get("SCOUT_DOCKER_HOSTS", "unix:///var/run/docker.sock").split(",") if h.strip()]
    for _url in _legacy:
        _alias = docker_host_label(_url)
        SOCKET_ALIASES[_alias] = _url
        SOCKET_URL_TO_ALIAS[_url] = _alias
        DOCKER_HOSTS.append(_url)

# Ingress hostnames from SCOUT_INGRESS_* env vars.
#   SCOUT_INGRESS_private=docker-host
#   SCOUT_INGRESS_remote=remote-docker-host
# Each var's suffix (lowercased) becomes the alias name; value is the hostname
# reachable from the browser for that socket's published ports.
INGRESS_HOSTS = {}  # alias -> hostname
for _key, _value in os.environ.items():
    if _key.startswith("SCOUT_INGRESS_") and _value.strip():
        _alias = _key[len("SCOUT_INGRESS_"):].lower()
        INGRESS_HOSTS[_alias] = _value.strip()


# Portal HTML — loaded from external file (SCOUT_PORTAL_FILE env, default /app/portal.html).
PORTAL_FILE = os.environ.get("SCOUT_PORTAL_FILE", "/app/portal.html")
try:
    with open(PORTAL_FILE, "r", encoding="utf-8") as _f:
        PORTAL_HTML = _f.read()
except FileNotFoundError:
    PORTAL_HTML = ""




def docker_host_label(docker_host):
    """Short display name for a docker daemon address (socket alias)."""
    if docker_host in SOCKET_URL_TO_ALIAS:
        return SOCKET_URL_TO_ALIAS[docker_host]
    if docker_host == "unix:///var/run/docker.sock":
        return "local"
    if docker_host.startswith("tcp://"):
        return docker_host[len("tcp://"):].rsplit(":", 1)[0]
    return docker_host

NON_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
METRIC_RE = re.compile(
    r'^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{([^}]*)\})?\s+'
    r'([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(?:\s+(\d+))?\s*$'
)
HELP_RE = re.compile(r'^#\s+HELP\s+(\S+)(?:\s+(.*))?$')
TYPE_RE = re.compile(r'^#\s+TYPE\s+(\S+)\s+(\w+)')
LABEL_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"')
LOOKS_PROM = re.compile(r'^[#A-Za-z_:]', re.M)

CHART_COLORS = ["#2563eb", "#059669", "#d97706", "#db2777", "#7c3aed",
                "#0891b2", "#be185d", "#ca8a04", "#64748b"]


def series_sid(cname, metric, labels):
    return "s-" + safe_key(f"{cname}|{metric}|{fingerprint(labels)}")


def series_label(labels):
    return fingerprint(labels) or "(no labels)"


def slug(s):
    return NON_SAFE.sub("-", s or "").strip("-") or "container"


def safe_key(s):
    return NON_SAFE.sub("_", s or "")


def now():
    return time.time()


def fmt_ts(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts))


def fmt_age(ts):
    d = now() - ts
    if d < 5: return "just now"
    if d < 60: return f"{int(d)}s ago"
    if d < 3600: return f"{int(d/60)}m ago"
    return f"{int(d/3600)}h ago"


def fmt_value(v):
    if v == int(v):
        return str(int(v))
    return f"{v:g}"


def fingerprint(labels):
    if not labels:
        return ""
    return "|".join(f"{k}={v}" for k, v in sorted(labels.items()))


def parse_labels(s):
    return {k: v for k, v in LABEL_RE.findall(s or "")}


def parse_text(text):
    helps, types, samples = {}, {}, []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = HELP_RE.match(line)
        if m:
            helps[m.group(1)] = m.group(2) or ""
            continue
        m = TYPE_RE.match(line)
        if m:
            types[m.group(1)] = m.group(2)
            continue
        if line.startswith("#"):
            continue
        m = METRIC_RE.match(line)
        if not m:
            continue
        samples.append({
            "name": m.group(1),
            "labels": parse_labels(m.group(2)),
            "value": float(m.group(3)),
            "ts": float(m.group(4)) if m.group(4) else None,
            "help": helps.get(m.group(1), ""),
            "type": types.get(m.group(1), ""),
        })
    return samples


# ---------------- docker discovery ----------------
def docker_containers(docker_host="unix:///var/run/docker.sock"):
    env = dict(os.environ)
    env["DOCKER_HOST"] = docker_host
    r = subprocess.run(["docker", "ps", "-a", "-q"], capture_output=True, text=True, timeout=20, env=env)
    if r.returncode != 0:
        raise RuntimeError("Docker inventory failed: " + r.stderr.strip()[:300])
    out = []
    ids = r.stdout.split()
    inspected = []
    for offset in range(0, len(ids), 100):
        batch = subprocess.run(
            ["docker", "inspect", "--type", "container", *ids[offset:offset + 100]],
            capture_output=True, text=True, timeout=30, env=env,
        )
        # Containers can disappear between list and inspect.
        try:
            inspected.extend(json.loads(batch.stdout or "[]"))
        except json.JSONDecodeError as exc:
            raise RuntimeError("Invalid Docker inspect response") from exc
        if batch.returncode and not batch.stdout.strip():
            raise RuntimeError("Docker inspect failed: " + batch.stderr.strip()[:300])
    for c in inspected:
        cfg = c.get("Config", {}) or {}
        net = c.get("NetworkSettings", {}) or {}
        ports = []
        for proto, bindings in (net.get("Ports") or {}).items():
            if not bindings:
                continue
            mm = re.match(r"(\d+)/(\w+)$", proto)
            if not mm:
                continue
            cp, pr = int(mm.group(1)), mm.group(2)
            for b in bindings:
                ports.append({
                    "container": cp,
                    "proto": pr,
                    "host_ip": b.get("HostIp") or "0.0.0.0",
                    "host_port": int(b["HostPort"]) if b.get("HostPort") else None,
                })
        nets = net.get("Networks") or {}
        ips = []
        for n in nets.values():
            ip = n.get("IPAddress")
            if ip and ip not in ips:
                ips.append(ip)
        top = net.get("IPAddress")
        if top and top not in ips:
            ips.append(top)
        labels = cfg.get("Labels") or {}
        out.append({
            "id": c.get("Id", "")[:12],
            "name": c.get("Name", "").lstrip("/"),
            "image": cfg.get("Image", ""),
            "docker_host": docker_host,
            "docker_host_label": docker_host_label(docker_host),
            "network_mode": c.get("HostConfig", {}).get("NetworkMode") or "default",
            "ips": ips,
            "labels": labels,
            "ports": ports,
            "state": (c.get("State") or {}).get("Status", ""),
            "started_at": (c.get("State") or {}).get("StartedAt", ""),
            # Compose project info from labels (set by `docker compose up`)
            "compose_project": labels.get("com.docker.compose.project", ""),
            "compose_service": labels.get("com.docker.compose.service", ""),
            "compose_files": [f.strip() for f in (labels.get("com.docker.compose.project.config_files") or "").split(",") if f.strip()],
            # Cron schedule label — container started by cron
            "cron_schedule": labels.get("docker-portal.cron.schedule") or labels.get("cron.schedule"),
            # Resource limits
            "mem_limit": (c.get("HostConfig", {}) or {}).get("Memory"),
            "mem_reservation": (c.get("HostConfig", {}) or {}).get("MemoryReservation"),
            "cpu_shares": (c.get("HostConfig", {}) or {}).get("CpuShares"),
            "cpu_period": (c.get("HostConfig", {}) or {}).get("CpuPeriod"),
            "cpu_quota": (c.get("HostConfig", {}) or {}).get("CpuQuota"),
        })
    return out


def build_targets(containers):
    targets = []
    seen = set()

    def add(docker_host, container_id, port, path, source, container):
        tkey = (docker_host, container_id, port, path)
        if tkey in seen:
            return
        seen.add(tkey)
        targets.append({
            "docker_host": docker_host,
            "docker_host_label": docker_host_label(docker_host),
            "container_id": container_id,
            "port": int(port),
            "path": path,
            "source": source,
            "container": container,
        })

    for c in containers:
        labels = c["labels"]
        # Opt-in only: scrape iff prometheus.io/scrape=true + prometheus.io/port set.
        if labels.get("prometheus.io/scrape") != "true":
            continue
        port = labels.get("prometheus.io/port")
        if not port:
            continue
        try:
            port = int(port)
        except ValueError:
            continue
        path = labels.get("prometheus.io/path") or METRICS_PATH
        docker_host = c.get("docker_host") or "unix:///var/run/docker.sock"
        add(docker_host, c["id"], port, path,
            f"exec:{c['docker_host_label']}:{c['name']}:{port}", c)

    for t in STATIC_TARGETS:
        if ":" not in t:
            continue
        host, port = t.rsplit(":", 1)
        add(None, None, int(port), METRICS_PATH, "static", None)

    return targets


def target_rid(t):
    """Unique key for a target."""
    if t.get("container_id"):
        return f"exec:{t.get('docker_host_label','remote')}:{t['container']['name']}:{t['port']}{t['path']}"
    return f"{t['host']}:{t['port']}{t['path']}"


def target_display(t):
    """Human-readable target label for the dashboard."""
    if t.get("container_id"):
        return f"{t.get('docker_host_label', 'remote')}/{t['container']['name']}:{t['port']}"
    return f"{t['host']}:{t['port']}"


# ---------------- scraping ----------------
# ---------------- scraping via docker exec (works for local + remote sockets) ----------------
# ---------------- proxy ----------------
def _docker_host_for_alias(alias):
    """Resolve a socket alias (e.g. 'private', 'public') to a docker daemon URL."""
    return SOCKET_ALIASES.get(alias)


def proxy_http(alias, container_name, port, path="/"):
    """Make an HTTP request to a port inside a container via docker exec.

    Tries nc → wget → curl → python3 → node inside the container (whichever
    is available), connects to 127.0.0.1:<port>, sends an HTTP request, and
    streams the response back. Works for both local (unix socket) and remote
    (TCP) docker daemons. No hard dependency on any single client.

    Returns (response_text, error_string_or_None).
    """
    docker_host = _docker_host_for_alias(alias)
    if docker_host is None:
        return None, f"unknown socket alias '{alias}'"

    # Find the container on this socket
    containers = docker_containers(docker_host)
    container_id = None
    for c in containers:
        if c.get("name") == container_name:
            container_id = c["id"]
            break
    if not container_id:
        return None, f"container '{container_name}' not found on socket '{alias}'"

    timeout_s = max(1, int(TIMEOUT))
    port = int(port)

    # Fallback chain inside the container: nc → wget → curl → python3 → node.
    # Each is tried in order; the first one that exists and succeeds wins.
    script = (
        f"if command -v nc >/dev/null 2>&1; then "
        f"printf 'GET {path} HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\nConnection: close\\r\\n\\r\\n' | nc -w {timeout_s} 127.0.0.1 {port}; "
        f"elif command -v wget >/dev/null 2>&1; then "
        f"wget -qO- --timeout={timeout_s} http://127.0.0.1:{port}{path}; "
        f"elif command -v curl >/dev/null 2>&1; then "
        f"curl -sfS --max-time {timeout_s} http://127.0.0.1:{port}{path}; "
        f"elif command -v python3 >/dev/null 2>&1; then "
        f"python3 -c 'import urllib.request,sys; sys.stdout.buffer.write(urllib.request.urlopen(sys.argv[1], timeout={timeout_s}).read())' http://127.0.0.1:{port}{path}; "
        f"elif command -v node >/dev/null 2>&1; then "
        f"node -e 'const http=require(\"http\"); http.get(\"http://127.0.0.1:{port}{path}\", r=>{{let d=\"\"; r.on(\"data\",c=>d+=c); r.on(\"end\",()=>process.stdout.write(d))}})'; "
        f"else "
        f"echo 'no http client (nc/wget/curl/python3/node) in container' >&2; exit 1; "
        f"fi"
    )

    cmd = ["docker"]
    if docker_host != "unix:///var/run/docker.sock":
        cmd += ["-H", docker_host]
    cmd += ["exec", container_id, "sh", "-c", script]

    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout_s + 5)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"[:160]

    if result.returncode != 0:
        err = (result.stderr or b"").decode("utf-8", "replace").strip()[:200]
        return None, err or "docker exec failed"

    return result.stdout.decode("utf-8", "replace"), None


# ---------------- storage ----------------
class Store:
    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, "series")
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.RLock()
        self.series = {}
        self._load()

    def _path(self, key):
        return os.path.join(self.dir, safe_key(key) + ".jsonl")

    def _load(self):
        cut = now() - RETENTION_SEC
        for fn in os.listdir(self.dir):
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(self.dir, fn)
            pts = []
            meta = {}
            with open(path) as f:
                first = True
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if first:
                        first = False
                        # New format: first line may be {"meta": {...}}
                        if isinstance(obj, dict) and "meta" in obj:
                            meta = obj["meta"]
                            continue
                        # Old format: line is [t, v]
                        t, v = obj
                        if t >= cut:
                            pts.append((float(t), float(v)))
                        continue
                    t, v = obj
                    if t >= cut:
                        pts.append((float(t), float(v)))
            if pts:
                pts = pts[-MAX_POINTS:]
                key = fn[:-len(".jsonl")]
                self.series[key] = {"meta": meta, "points": pts}

    def _persist(self, key):
        s = self.series[key]
        cut = now() - RETENTION_SEC
        pts = [(t, v) for (t, v) in s["points"] if t >= cut][-MAX_POINTS:]
        s["points"] = pts
        with open(self._path(key), "w") as f:
            if s.get("meta"):
                f.write(json.dumps({"meta": s["meta"]}) + "\n")
            for t, v in pts:
                f.write(json.dumps([t, v]) + "\n")

    def add(self, key, meta, t, v):
        with self.lock:
            s = self.series.get(key)
            if s is None:
                s = {"meta": dict(meta), "points": []}
                self.series[key] = s
            s["meta"].update(meta)
            s["points"].append((float(t), float(v)))
            if len(s["points"]) > MAX_POINTS:
                s["points"] = s["points"][-MAX_POINTS:]
            self._persist(key)

    def snapshot(self):
        with self.lock:
            return {k: {"meta": dict(v["meta"]), "points": list(v["points"])}
                    for k, v in self.series.items()}

    def series_for_container(self, cname):
        with self.lock:
            matched = {}
            for k, v in self.series.items():
                meta = v.get("meta", {}) or {}
                labels = meta.get("labels", {}) or {}
                metric = meta.get("metric", "") or ""
                # Primary match: series that belong to container cname (via labels)
                if labels.get("container") == cname:
                    matched[k] = v
                # Secondary match: host-level container stats exported by cname's
                # /metrics endpoint (docker_container_* metrics scraped from cname,
                # about any container). This makes viewing docker-portal show CPU
                # for all containers, since docker-portal's /metrics exports them.
                elif meta.get("container") == cname and metric in ("cpu_usage_percent", "memory_usage_bytes", "network_receive_bytes_total", "network_transmit_bytes_total"):
                    matched[k] = v
                # Fallback: scraper-level metrics with no target labels
                elif not labels and meta.get("container") == cname:
                    matched[k] = v
            # Deduplicate by label signature, keeping the series with most points
            deduped = {}
            for k, v in matched.items():
                sig = str(sorted((v.get("meta", {}).get("labels", {}) or {}).items()))
                if sig not in deduped or len(v.get("points", [])) > len(deduped[sig].get("points", [])):
                    deduped[sig] = v
            return deduped

    def forget(self, cname, metric=None):
        """Drop series for a container (optionally one metric). Returns removed keys."""
        with self.lock:
            removed = []
            for key in list(self.series.keys()):
                if not key.startswith(cname + "|"):
                    continue
                meta = self.series[key]["meta"]
                if metric is not None and meta.get("metric") != metric:
                    continue
                try:
                    os.remove(self._path(key))
                except FileNotFoundError:
                    pass
                del self.series[key]
                removed.append(key)
            return removed


# ---------------- application ----------------
class App:
    def __init__(self):
        self.store = Store(DATA_DIR)
        self.lock = threading.RLock()
        self.containers = []
        self.targets = []
        self.results = {}
        self.slug_to_name = {}
        self.socket_to_host = {}
        self.inventory_lock = threading.Lock()
        self.inventory_time = 0.0
        self.lifecycle_lock = threading.Lock()
        self.lifecycle_pending = set()
        self.stop = threading.Event()
        self.resource_metrics_cache = ""
        self.resource_metrics_cache_time = 0.0
        self.resource_metrics_lock = threading.Lock()
        # Start cron scheduler background thread
        self._cron_thread = threading.Thread(target=cron_loop, args=(self,), daemon=True)
        self._cron_thread.start()

    def ensure_inventory(self, max_age=5):
        with self.inventory_lock:
            if time.monotonic() - self.inventory_time >= max_age:
                self.refresh_targets()

    def refresh_targets(self):
        all_containers = []
        for docker_host in DOCKER_HOSTS:
            all_containers.extend(docker_containers(docker_host))
        targets = build_targets(all_containers)
        with self.lock:
            self.containers = all_containers
            self.targets = targets
            self.slug_to_name = {slug(c["name"]): c["name"] for c in all_containers}
            self.socket_to_host = {}
            for docker_host in DOCKER_HOSTS:
                label = docker_host_label(docker_host)
                self.socket_to_host[label] = docker_host
            for t in targets:
                if not t.get("container"):
                    self.slug_to_name[slug(f"static:{t['host']}:{t['port']}")] = f"static:{t['host']}:{t['port']}"
            self.inventory_time = time.monotonic()
        return len(targets)

    def get_resource_metrics(self):
        """Return Prometheus resource metrics, refreshing container targets first
        at most once per five seconds so concurrent portal requests share the
        same Docker discovery and stats sweep."""
        with self.resource_metrics_lock:
            now = time.time()
            if self.resource_metrics_cache and now - self.resource_metrics_cache_time < 5:
                return self.resource_metrics_cache

            # Refresh container list so recently started/stopped containers are
            # reflected in the uptime metric sign.
            try:
                self.ensure_inventory()
            except Exception:
                pass
            text = resource_metrics_prometheus(self)
            with self.lock:
                self.resource_metrics_cache = text
                self.resource_metrics_cache_time = time.time()
            return text

# ---------------- rendering ----------------
def uplot_html(title, series, mid, chart_path, api_path, w=760, h=280):
    """Canvas + uPlot init script for one metric chart. series: list of {label, sid, points, color, active, labels}"""
    esc = html.escape
    series = list(series)
    for i, s in enumerate(series):
        s.setdefault("color", CHART_COLORS[i % len(CHART_COLORS)])
        s.setdefault("active", True)
    active = [s for s in series if s["active"]]
    pts_all = [(t, v) for s in active for (t, v) in s["points"]]
    if not pts_all:
        return f"<div class='note'>no data</div>"
    data_json = json.dumps(series)
    return (
        f"<canvas id='uplot-{mid}' width='{w}' height='{h}' style='border:1px solid #e2e8f0;background:#fff'></canvas>"
        f"<script>initUplot('{mid}', {data_json}, '{chart_path}', '{api_path}');</script>"
    )


PAGE_CSS = """
<style>
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;margin:0;padding:24px;background:#f8fafc;color:#1e293b}
h1{font-size:22px;margin:0 0 8px 0}
a{color:#2563eb;text-decoration:none}
a:hover{text-decoration:underline}
table{border-collapse:collapse;width:100%;margin:16px 0;background:#ffffff}
th,td{border:1px solid #e2e8f0;padding:8px 10px;text-align:left;font-size:14px}
th{background:#f1f5f9;color:#475569}
tr:nth-child(even)td{background:#fafafa}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:600}
.ok{background:#dcfce7;color:#166534}
.bad{background:#fee2e2;color:#991b1b}
.unk{background:#e2e8f0;color:#475569}
.metric{display:inline-block;border:1px solid #e2e8f0;border-radius:8px;padding:6px 10px;margin:4px 6px 4px 0;background:#fff}
.metric b{color:#0f172a}
.metric .v{color:#2563eb;font-weight:700}
.note{color:#64748b;margin:8px 0}
.btn{background:#2563eb;color:#fff;border:none;padding:6px 14px;border-radius:8px;cursor:pointer}
.btn:hover{background:#1d4ed8}
.chart{margin:20px 0;border:1px solid #e2e8f0;border-radius:8px;background:#fff}
.chip{display:inline-block;background:#f1f5f9;border-radius:10px;padding:2px 8px;font-size:12px;margin-right:6px;color:#475569}
.fgroup{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:6px 0}
.fk{font-size:12px;color:#475569;min-width:70px}
.fbtn{background:#fff;border:1px solid #cbd5e1;padding:2px 8px;border-radius:12px;font-size:12px;cursor:pointer;white-space:nowrap}
.fbtn.selected{background:#2563eb;color:#fff;border-color:#2563eb}
.fbtn:hover:not(.selected){background:#f8fafc}
.fall{font-size:11px;padding:1px 6px;background:#f1f5f9}
.filters{margin:8px 0;border-top:1px solid #e2e8f0;padding-top:8px}
</style>
<script>
function initUplot(mid, specs, chartPath, apiPath){
  var el = document.getElementById('uplot-' + mid);
  if(!el || typeof uPlot === 'undefined'){ return; }
  var filters = {}, keys = {};
  specs.forEach(function(s){ for(var k in s.labels) keys[k] = 1; });
  Object.keys(keys).forEach(function(k){ filters[k] = new Set(); });
  function fmt(v){ return Number.isFinite(v) && v % 1 === 0 ? String(Math.round(v)) : String(v); }
  function activeSpecs(){
    return specs.filter(function(s){
      for(var k in filters){
        var sel = filters[k];
        if(sel.size && !sel.has(s.labels[k] || '')){ return false; }
      }
      return true;
    });
  }
  function columnarData(slist){
    if(!slist.length){ return [[]]; }
    var cols = [slist[0].points.map(function(p){ return p[0]; })];
    slist.forEach(function(s){ cols.push(s.points.map(function(p){ return p[1]; })); });
    return cols;
  }
  function buildOpts(slist){
    var series = [{label: "time", value: function(v){ return new Date(v*1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}); }}];
    slist.forEach(function(s){ series.push({label: s.label, width: 2, stroke: s.color}); });
    return { width: 760, height: 260, series: series, axes: [{show: true}, {show: true}] };
  }
  function plot(){
    var act = activeSpecs();
    var data = columnarData(act);
    var opts = buildOpts(act);
    var inst = window['_uplot_' + mid];
    if(inst){ uPlot.setData(opts, data, inst); }
    else { window['_uplot_' + mid] = new uPlot(opts, data, el); }
    var cur = {};
    act.forEach(function(s){
      if(s.points.length){ cur[s.label] = fmt(s.points[s.points.length - 1][1]); }
    });
    var cd = document.getElementById('cur-' + mid);
    if(cd){ cd.innerHTML = '<b>current:</b> {' + Object.entries(cur).map(function(e){ return e[0] + '=' + e[1]; }).join(', ') + '}'; }
  }
  function refresh(){
    fetch(apiPath).then(function(r){ return r.json(); }).then(function(fresh){
      var byLabels = {};
      fresh.forEach(function(s){ byLabels[JSON.stringify(s.labels)] = s.points; });
      specs.forEach(function(s){ var p = byLabels[JSON.stringify(s.labels)]; if(p){ s.points = p; } });
      plot();
    }).catch(function(){});
  }
  setInterval(refresh, 15000);
  function toggle(k, v){
    var sel = filters[k];
    if(sel.has(v)){ sel.delete(v); } else { sel.add(v); }
    plot();
  }
  function reset(k){ filters[k] = new Set(); plot(); }
  var cont = document.getElementById('flt-' + mid);
  cont.addEventListener('click', function(e){
    var b = e.target;
    if(!b.classList.contains('fbtn') && !b.classList.contains('fall')){ return; }
    e.preventDefault();
    var k = b.dataset.k, v = b.dataset.v;
    if(b.classList.contains('fall')){ reset(k); } else { toggle(k, v); }
  });
  plot();
}
</script>
<link rel="stylesheet" href="https://unpkg.com/uplot@1.6.22/dist/uPlot.min.css">
<script defer src="https://unpkg.com/uplot@1.6.22/dist/uPlot.iife.min.js"></script>
"""


def dashboard_html(app):
    with app.lock:
        containers = list(app.containers)
        targets = list(app.targets)
        results = dict(app.results)
        series_all = app.store.snapshot()
    by_container = defaultdict(list)
    for t in targets:
        cname = t["container"]["name"] if t.get("container") else "__static__"
        by_container[cname].append(t)
    lines = ["<h1>metrics-scout</h1>",
             f"<p class='note'>Resource metrics via /proxy/socket/private/docker-portal/9099/metrics (all containers)</p>"]
    if not containers:
        lines.append("<p class='note'>No running containers found (or Docker socket unavailable).</p>")
    lines.append("<table><tr><th>Service / container</th><th>Image</th><th>Compose service</th>"
                 "<th>Targets</th><th>Last scrape</th><th>Metrics (current)</th><th></th></tr>")
    for c in containers:
        cname = c["name"]
        ctargets = [t for t in by_container.get(cname, [])]
        sres = []
        for t in ctargets:
            rid = target_rid(t)
            sres.append(results.get(rid, {"ok": None, "n": 0, "ts": 0}))
        any_ok = any(x["ok"] for x in sres)
        last_ts = max((x["ts"] for x in sres if x["ts"]), default=0)
        status = "ok" if any_ok else ("fail" if sres else "none")
        badge = {"ok": "<span class='badge ok'>scraping</span>",
                 "fail": "<span class='badge bad'>endpoint down</span>",
                 "none": "<span class='badge unk'>no targets</span>"}[status]
        series = app.store.series_for_container(cname)
        chips = []
        for key, s in series.items():
            meta = s["meta"]
            pts = s["points"]
            cur = fmt_value(pts[-1][1]) if pts else "–"
            chips.append(f"<span class='metric'><b>{html.escape(meta['metric'])}:</b> "
                         f"<span class='v'>{html.escape(cur)}</span></span>")
        target_txt = ", ".join(f"{html.escape(t['source'])} {target_display(t)}" for t in ctargets) or "—"
        service = c["labels"].get("com.docker.compose.service", "")
        lines.append(
            f"<tr><td><a href='/service/{slug(cname)}'>{html.escape(cname)}</a>"
            f"{' <span class=chip>compose</span>' if service else ''}</td>"
            f"<td>{html.escape(c['image'])}</td>"
            f"<td>{html.escape(service) or '—'}</td>"
            f"<td>{target_txt}</td>"
            f"<td>{badge} {fmt_age(last_ts) if last_ts else '—'}</td>"
            f"<td>{' '.join(chips) if chips else '—'}</td>"
            f"<td><a href='/service/{slug(cname)}'>charts &rarr;</a></td></tr>")
    static = by_container.get("__static__", [])
    if static:
        chips = []
        for key, s in series_all.items():
            meta = s["meta"]
            if meta.get("source") == "static":
                pts = s["points"]
                chips.append(f"<span class='metric'><b>{html.escape(meta['container'])} {html.escape(meta['metric'])}:</b> "
                             f"<span class='v'>{fmt_value(pts[-1][1]) if pts else '–'}</span></span>")
        lines.append(
            f"<tr><td>static targets</td><td>—</td><td>—</td>"
            f"<td>{', '.join(t['host']+':'+str(t['port']) for t in static)}</td>"
            f"<td>scraped</td><td>{' '.join(chips) if chips else '—'}</td><td></td></tr>")
    lines.append("</table>")
    return PAGE_CSS + "\n".join(lines)


def service_page(app, slug_name):
    cname = app.slug_to_name.get(slug_name)
    with app.lock:
        container = next((c for c in app.containers if c["name"] == cname), None) if cname else None
        results = dict(app.results)
        targets = list(app.targets)
    if not container:
        # static target (no Docker container behind it)
        static = next((t for t in targets if not t.get("container")
                       and f"static:{t['host']}:{t['port']}" == cname), None) if cname and cname.startswith("static:") else None
        if static is None:
            return PAGE_CSS + f"<h1>Not found</h1><p class='note'>Unknown service {html.escape(slug_name)}</p><p><a href='/'>back</a></p>"
        container = {"name": cname, "image": "—", "state": "—", "network_mode": "—",
                     "ports": [{"host_ip": static["host"], "host_port": static["port"],
                                "container": static["port"], "proto": "tcp"}],
                     "labels": {}}
    series = app.store.series_for_container(cname)
    ports_txt = ", ".join(f"{p['host_ip']}:{p['host_port']}&#8594;{p['container']}/{p['proto']}" for p in container["ports"]) or "none published"
    lines = [f"<h1>{html.escape(cname)}</h1>",
             f"<p class='note'><a href='/'>&larr; back to dashboard</a> | charts update live (no page reload)</p>",
             "<table><tr><th>key</th><th>value</th></tr>",
             f"<tr><td>Image</td><td>{html.escape(container['image'])}</td></tr>",
             f"<tr><td>State</td><td>{html.escape(container['state'])}</td></tr>",
             f"<tr><td>Network mode</td><td>{html.escape(container['network_mode'])}</td></tr>",
             f"<tr><td>Ports</td><td>{ports_txt}</td></tr>"]
    labs = container["labels"]
    if labs:
        show = {k: v for k, v in labs.items() if k.startswith("com.docker.compose") or k.startswith("prometheus.io")}
        if show:
            lines.append("<tr><td>Labels</td><td>" + ", ".join(
                f"{html.escape(k)}={html.escape(v)}" for k, v in sorted(show.items())) + "</td></tr>")
    lines.append("</table>")
    if not series:
        lines.append("<p class='note'>No metrics collected yet for this service.</p>")
    else:
        # per-service "forget all metrics" button
        confirm_all = "return confirm(" + json.dumps("Forget all metrics for " + html.escape(cname) + "?") + ")"
        lines.append(
            f"<form class='note' style='display:inline' onsubmit='{confirm_all}'>"
            f"<button class='btn' type='submit' "
            f"formaction='/api/forget/{slug(cname)}' formmethod='post'>"
            f"forget all metrics</button></form>")
        # group series by metric name -> one faceted-filter chart per metric
        by_metric = defaultdict(list)
        for key, s in series.items():
            by_metric[s["meta"]["metric"]].append((key, s))
        for metric, items in sorted(by_metric.items()):
            meta0 = items[0][1]["meta"]
            specs = []
            for i, (key, s) in enumerate(items):
                labels = s["meta"].get("labels", {})
                specs.append({
                    "label": series_label(labels),
                    "sid": series_sid(cname, metric, labels),
                    "points": s["points"],
                    "color": CHART_COLORS[i % len(CHART_COLORS)],
                    "active": True,
                    "labels": labels,
                })
            mid = safe_key(metric)
            fkeys = {}
            for sp in specs:
                for k, v in sp["labels"].items():
                    fkeys.setdefault(k, set()).add(v)
            fgroups = ""
            for k in sorted(fkeys):
                vals = sorted(fkeys[k])
                btns = "".join(
                    f"<button class='fbtn' data-k='{html.escape(k)}' data-v='{html.escape(v)}'>{html.escape(v)}</button>"
                    for v in vals)
                fgroups += (
                    f"<div class='fgroup'><span class='fk'>{html.escape(k)}=</span>"
                    f"{btns} <button class='fall' data-k='{html.escape(k)}'>all</button></div>")
            data_json = json.dumps(specs)
            chart_path = "/chart/" + slug(cname) + "/" + urllib.parse.quote(metric, safe="")
            confirm_one = "return confirm(" + json.dumps("Forget metric " + html.escape(metric) + "?") + ")"
            chart_html = (
                f"<div class='chart'><h4>{html.escape(metric)}"
                f" <span class='chip'>{html.escape(meta0.get('type','') or '-')}</span>"
                f" <span class='v' id='cur-{mid}' style='float:right'></span></h4>"
                f"<p class='note'>{html.escape(meta0.get('help',''))}"
                f" &middot; source: {html.escape(meta0.get('source',''))}"
                f" &middot; endpoint: {html.escape(meta0.get('endpoint',''))}</p>"
            )
            chart_html += uplot_html(
                f"{html.escape(cname)} / {html.escape(metric)}", specs, mid, chart_path,
                ""
            )
            chart_html += (
                f"<form class='note' style='display:inline' onsubmit='{confirm_one}'>"
                f"<button class='btn' type='submit' "
                f"formaction='/api/forget/{slug(cname)}/{urllib.parse.quote(metric, safe='')}' formmethod='post'>"
                f"forget this metric</button></form></div>"
            )
            lines.append(chart_html)
    return PAGE_CSS + "\n".join(lines)


# ---------------- HTTP handler ----------------

def parse_cpu_perc(s):
    try:
        return float(str(s).strip().rstrip('%'))
    except (ValueError, AttributeError):
        return 0.0

def parse_mem_size(s):
    s = str(s).strip()
    # Check longer suffixes first so 'MiB' isn't matched by 'B'
    mult = [('KiB',1024),('MiB',1024**2),('GiB',1024**3),('TiB',1024**4),
            ('KB',1000),('MB',1000**2),('GB',1000**3),('TB',1000**4),
            ('B',1)]
    for suffix, m in mult:
        if s.endswith(suffix):
            try:
                return float(s[:-len(suffix)]) * m
            except ValueError:
                return 0
    try:
        return float(s)
    except ValueError:
        return 0

def docker_stats_one(docker_host, container):
    cmd = ['docker']
    if docker_host != 'unix:///var/run/docker.sock':
        cmd += ['--host', docker_host]
    cmd += ['stats', '--no-stream', '--format', '{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}', container]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        line = r.stdout.strip()
        if not line:
            return None
        parts = line.split('|')
        mem_usage = parts[1] if len(parts) > 1 else ''
        # MemUsage format: "32.66MiB / 15.61GiB" — take just current usage
        if ' / ' in mem_usage:
            mem_usage = mem_usage.split(' / ')[0]
        net_io = parts[3] if len(parts) > 3 else ''
        # NetIO format: "1.23MB / 4.56MB" — rx / tx
        net_rx = 0
        net_tx = 0
        if ' / ' in net_io:
            rx_str, tx_str = net_io.split(' / ', 1)
            net_rx = parse_mem_size(rx_str.strip())
            net_tx = parse_mem_size(tx_str.strip())
        return {
            'cpu_perc': parse_cpu_perc(parts[0]) if len(parts) > 0 else 0,
            'mem_usage': mem_usage,
            'mem_perc': parse_cpu_perc(parts[2]) if len(parts) > 2 else 0,
            'net_rx': net_rx,
            'net_tx': net_tx,
        }
    except Exception:
        return None

def resource_metrics_prometheus(app):
    """Generate Prometheus text with CPU/memory/network/uptime metrics for ALL containers.
    Runs docker stats in parallel across running containers for speed.
    """
    lines = []
    lines.append("# HELP cpu_usage_percent CPU usage percentage")
    lines.append("# TYPE cpu_usage_percent gauge")
    lines.append("# HELP memory_usage_bytes Memory usage in bytes")
    lines.append("# TYPE memory_usage_bytes gauge")
    lines.append("# HELP network_receive_bytes_total Network receive bytes total")
    lines.append("# TYPE network_receive_bytes_total counter")
    lines.append("# HELP network_transmit_bytes_total Network transmit bytes total")
    lines.append("# TYPE network_transmit_bytes_total counter")
    lines.append("# HELP container_uptime_seconds Container uptime in seconds (positive when running, negative of last uptime when stopped)")
    lines.append("# TYPE container_uptime_seconds gauge")

    with app.lock:
        containers = list(app.containers)

    ts = int(time.time() * 1000)
    now = time.time()

    # Fetch stats for running containers in parallel
    running_containers = [c for c in containers if c.get("state") == "running"]

    def fetch_one(c):
        cname = c.get("name", "unknown")
        socket_label = c.get("docker_host_label", "local")
        docker_host = app.socket_to_host.get(socket_label, "unix:///var/run/docker.sock")
        stats = docker_stats_one(docker_host, cname)
        return (cname, socket_label, stats)

    running_stats = {}
    if running_containers:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(fetch_one, c) for c in running_containers]
            for f in as_completed(futures):
                try:
                    cname, socket_label, stats = f.result(timeout=5)
                    running_stats[cname] = (socket_label, stats)
                except Exception:
                    continue

    for c in containers:
        cname = c.get("name", "unknown")
        socket_label = c.get("docker_host_label", "local")
        labels = f'container="{cname}",socket="{socket_label}"'

        if c.get("state") == "running" and cname in running_stats:
            _, stats = running_stats[cname]
            cpu = stats.get("cpu_perc", 0) if stats else 0
            mem_bytes = parse_mem_size(stats.get("mem_usage", "0")) if stats else 0
            net_rx = stats.get("net_rx", 0) if stats else 0
            net_tx = stats.get("net_tx", 0) if stats else 0
            lines.append(f'cpu_usage_percent{{{labels}}} {cpu} {ts}')
            lines.append(f'memory_usage_bytes{{{labels}}} {mem_bytes} {ts}')
            lines.append(f'network_receive_bytes_total{{{labels}}} {net_rx} {ts}')
            lines.append(f'network_transmit_bytes_total{{{labels}}} {net_tx} {ts}')

            # Uptime: positive when running
            started_epoch = _parse_started_at(c.get("started_at", ""))
            if started_epoch:
                uptime = now - started_epoch
            else:
                uptime = 0
            _container_last_uptime[cname] = max(uptime, 0)
            lines.append(f'container_uptime_seconds{{{labels}}} {uptime:.0f} {ts}')
        else:
            # Stopped container: negative uptime (last known value, 0 if never tracked)
            uptime = -_container_last_uptime.get(cname, 0)
            lines.append(f'container_uptime_seconds{{{labels}}} {uptime:.0f} {ts}')

    return "\n".join(lines) + "\n"

class Handler(BaseHTTPRequestHandler):
    app = None

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            body = PORTAL_HTML
            self._send(200, body)
            return
        if path == "/favicon.ico":
            self._send(204, "")
            return
        if path == "/portal":
            body = PORTAL_HTML
            self._send(200, body)
            return
        if path == "/api/snapshot":
            with self.app.lock:
                snap = self.app.store.snapshot()
            self._send(200, json.dumps(snap, default=str), "application/json")
            return
        if path == "/metrics":
            lines = [
                "# HELP scout_up Scout is up",
                "# TYPE scout_up gauge",
                "scout_up 1",
            ]
            self._send(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4; charset=utf-8")
            return
        m = re.match(r"^/proxy/socket/([^/]+)/([^/]+)/(\d+)(/.*)?$", path)
        if m:
            alias = m.group(1)
            container_name = m.group(2)
            port = int(m.group(3))
            proxy_path = m.group(4) or "/"
            response, error = proxy_http(alias, container_name, port, proxy_path)
            if error:
                self._send(502, f"proxy error: {error}", "text/plain; charset=utf-8")
                return
            # Strip HTTP status line and headers from the proxied response,
            # return just the body so the frontend gets clean metrics text.
            body = response
            if "\r\n\r\n" in body:
                body = body.split("\r\n\r\n", 1)[1]
            elif "\n\n" in body:
                body = body.split("\n\n", 1)[1]

            # When proxying /metrics, append resource metrics for ALL containers
            # so the frontend gets uniform metrics from a single endpoint.
            if proxy_path.rstrip("/") == "/metrics":
                try:
                    resource_text = self.app.get_resource_metrics()
                    if resource_text.strip():
                        body += "\n" + resource_text
                except Exception:
                    pass

            self._send(200, body, "text/plain; charset=utf-8")
            return
        m = re.match(r"^/service/([^/]+)$", path)
        if m:
            self._send(200, service_page(self.app, urllib.parse.unquote(m.group(1))))
            return
        m = re.match(r"^/chart/([^/]+)/(.+)$", path)
        if m:
            slug_name = urllib.parse.unquote(m.group(1))
            metric = urllib.parse.unquote(m.group(2))
            qs = urllib.parse.parse_qs(parsed.query)
            filters = {}
            for fv in qs.get("f", []):
                if "=" in fv:
                    k, v = fv.split("=", 1)
                    filters.setdefault(k, []).append(v)
            self._send(200, self.app.chart_svg(slug_name, metric, filters), "image/svg+xml")
            return
        if path == "/api/containers":
            try:
                self.app.ensure_inventory()
            except Exception as exc:
                self._send(503, "Inventory unavailable: " + str(exc), "text/plain")
                return
            with self.app.lock:
                containers = list(self.app.containers)
                targets = list(self.app.targets)
            names_with_targets = set()
            for t in targets:
                if t.get("container"):
                    names_with_targets.add(t["container"]["name"])
            # All running containers support docker stats — resource metrics
            # are exposed via /proxy/socket/.../metrics (aggregated for all containers).
            out = []
            for c in containers:
                socket = c.get("docker_host_label", "local")
                published_ports = sorted(
                    {p["host_port"] for p in (c.get("ports") or []) if p.get("host_port")}
                )
                labels = c.get("labels", {}) or {}
                prom_port = labels.get("prometheus.io/port")
                prom_path = labels.get("prometheus.io/path") or "/metrics"
                ingress_host = INGRESS_HOSTS.get(socket)
                web_endpoints = resolve_web_endpoints(c, ingress_host or "")
                has_web = bool(web_endpoints)
                out.append({
                    "name": c["name"],
                    "image": c.get("image", "—"),
                    "state": c.get("state", "—"),
                    "network_mode": c.get("network_mode", "—"),
                    "socket": socket,
                    "published_ports": published_ports,
                    "prometheus_port": prom_port,
                    "prometheus_path": prom_path,
                    "ingress_host": ingress_host or "",
                    "has_metrics": labels.get('prometheus.io/scrape') == 'true',
                    "has_web": has_web,
                    "web_endpoints": web_endpoints,
                    "started_at": c.get("started_at", ""),
                    "compose_project": c.get("compose_project", ""),
                    "compose_service": c.get("compose_service", ""),
                    "compose_files": c.get("compose_files", []),
                    "cron_schedule": c.get("cron_schedule", ""),
                    "targets": [t for t in targets if t.get("container") and t["container"]["name"] == c["name"]],
                })
            self._send(200, json.dumps({"containers": out, "results": self.app.results}, indent=1, default=str), "application/json")
            return
        if path.startswith("/api/logs/"):
            rest = path[len("/api/logs/"):]
            parts = rest.split("/", 1)
            if len(parts) != 2:
                self._send(400, "use /api/logs/<socket>/<container>")
                return
            socket = urllib.parse.unquote(parts[0])
            container = urllib.parse.unquote(parts[1])
            import subprocess
            query = urllib.parse.parse_qs(parsed.query)
            follow = query.get("follow", ["0"])[0] == "1"
            try:
                docker_host = self.app.socket_to_host.get(socket, socket if socket != "local" else "unix:///var/run/docker.sock")
                cmd = ["docker"]
                if socket != "local":
                    cmd += ["--host", docker_host]
                cmd += ["logs", "--timestamps", "--tail", "200"]
                if follow:
                    cmd.append("--follow")
                cmd.append(container)
                if follow:
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    try:
                        for line in proc.stdout:
                            self.wfile.write(line.encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        proc.terminate()
                        proc.wait(timeout=2)
                else:
                    out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                    body = out.stdout
                    if out.stderr:
                        body += "\n--- STDERR ---\n" + out.stderr
                    self._send(200, body, "text/plain; charset=utf-8")
            except subprocess.TimeoutExpired:
                self._send(504, "docker logs timed out", "text/plain")
            except FileNotFoundError:
                self._send(500, "docker binary not found", "text/plain")
            except Exception as e:
                self._send(500, str(e), "text/plain")
            return
        if path.startswith("/api/container/"):
            self._send(405, "Use POST for container actions", "text/plain")
            return
        if path.startswith("/api/stats/"):
            rest = path[len("/api/stats/"):]
            parts = rest.split("/", 1)
            if len(parts) != 2:
                self._send(400, "use /api/stats/<socket>/<container>")
                return
            socket = urllib.parse.unquote(parts[0])
            container = urllib.parse.unquote(parts[1])
            import subprocess
            try:
                docker_host = self.app.socket_to_host.get(socket, socket if socket != "local" else "unix:///var/run/docker.sock")
                cmd = ["docker"]
                if socket != "local":
                    cmd += ["--host", docker_host]
                cmd += ["stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}", container]
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if out.returncode != 0:
                    self._send(500, out.stderr or "docker stats failed", "text/plain")
                    return
                line = out.stdout.strip()
                if not line:
                    self._send(200, json.dumps({"cpu": "—", "mem": "—", "memPerc": "—", "net": "—"}), "application/json")
                    return
                sp = line.split("|")
                cpu = sp[0] if len(sp) > 0 else "—"
                mem = sp[1] if len(sp) > 1 else "—"
                memPerc = sp[2] if len(sp) > 2 else "—"
                net = sp[3] if len(sp) > 3 else "—"
                # Parse "RX / TX" from NetIO (e.g. "64B / 1.23MB")
                netRx = "—"
                netTx = "—"
                if net != "—" and "/" in net:
                    parts = net.split("/", 1)
                    netRx = parts[0].strip() if len(parts) > 0 else "—"
                    netTx = parts[1].strip() if len(parts) > 1 else "—"
                self._send(200, json.dumps({"cpu": cpu, "mem": mem, "memPerc": memPerc, "netRx": netRx, "netTx": netTx}), "application/json")
            except subprocess.TimeoutExpired:
                self._send(504, "docker stats timed out", "text/plain")
            except FileNotFoundError:
                self._send(500, "docker binary not found", "text/plain")
            except Exception as e:
                self._send(500, str(e), "text/plain")
            return
        if path.startswith("/static/"):
            filename = path[len("/static/"):]
            static_dir = os.environ.get("SCOUT_STATIC_DIR", "/app/static")
            fpath = os.path.join(static_dir, filename)
            try:
                with open(fpath, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                body = b"static file not found"
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            ctype = {
                ".js": "application/javascript",
                ".css": "text/css",
            }.get(os.path.splitext(filename)[1], "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self._send(404, "not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/api/container/"):
            parts = path[len("/api/container/"):].split("/")
            if len(parts) != 3:
                self._send(400, "Use /api/container/<socket>/<container>/<action>", "text/plain")
                return
            socket, container, action = map(urllib.parse.unquote, parts)
            status, body = execute_lifecycle(self.app, socket, container, action)
            self._send(status, body, "text/plain; charset=utf-8")
            return
        m = re.match(r"^/api/forget/([^/]+)(?:/(.+))?$", path)
        if m:
            slug_name = urllib.parse.unquote(m.group(1))
            metric = urllib.parse.unquote(m.group(2)) if m.group(2) else None
            cname = self.app.slug_to_name.get(slug_name)
            if not cname:
                self._send(404, "not found")
                return

            removed = self.app.store.forget(cname, metric)
            self._send(200, json.dumps({"removed": removed}, indent=1), "application/json")
            return
        self._send(404, "not found")


def chart_svg(self_app, slug_name, metric, filters=None):
    cname = self_app.slug_to_name.get(slug_name)
    if not cname:
        return uplot_html("not found", [], safe_key(metric), "", "")
    series = []
    for i, (key, s) in enumerate(self_app.store.series_for_container(cname).items()):
        if s["meta"].get("metric") != metric:
            continue
        labels = s["meta"].get("labels", {})
        active = True
        if filters:
            for k, vals in filters.items():
                if vals and labels.get(k) not in vals:
                    active = False
                    break
        series.append({
            "label": series_label(labels),
            "sid": series_sid(cname, metric, labels),
            "points": s["points"],
            "color": CHART_COLORS[i % len(CHART_COLORS)],
            "active": active,
        })
    if not series:
        return uplot_html("no data", [], safe_key(metric), "", "")
    return uplot_html(f"{cname} / {metric}", series, safe_key(metric), "", "")


App.chart_svg = chart_svg


def main():
    app = App()
    app.ensure_inventory()
    n = len(app.targets)
    server = ThreadingHTTPServerReuse(("0.0.0.0", LISTEN_PORT), Handler)
    Handler.app = app
    print(f"docker-portal: listening on :{LISTEN_PORT} ({n} target(s))", flush=True)
    # Download static assets for portal
    import urllib.request
    static_dir = os.environ.get("SCOUT_STATIC_DIR", "/app/static")
    os.makedirs(static_dir, exist_ok=True)
    static_assets = {
        "xterm.js": "https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js",
        "xterm.min.css": "https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.min.css",
        "uPlot.iife.min.js": "https://cdn.jsdelivr.net/npm/uplot@1.6.22/dist/uPlot.iife.min.js",
        "uPlot.min.css": "https://cdn.jsdelivr.net/npm/uplot@1.6.22/dist/uPlot.min.css",
    }
    for fname, url in static_assets.items():
        fpath = os.path.join(static_dir, fname)
        if not os.path.exists(fpath):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    with open(fpath, "wb") as f:
                        f.write(r.read())
                print(f"metrics-scout: downloaded static asset {fname}", flush=True)
            except Exception as e:
                print(f"metrics-scout: failed to download {fname}: {e}", flush=True)


    if HAS_WEBSOCKETS:
        ws_port = int(os.environ.get("SCOUT_WS_PORT", "9100"))

        def _ws_runner():
            async def terminal_handler(websocket):
                # path like /terminal/<socket>/<container>
                path = websocket.request.path
                parts = path.strip("/").split("/")
                if len(parts) < 3 or parts[0] != "terminal":
                    await websocket.close(1008, "bad path")
                    return
                socket = parts[1]
                container = parts[2]
                import pty, select
                master, slave = pty.openpty()
                docker_host = app.socket_to_host.get(socket, socket if socket != "local" else "unix:///var/run/docker.sock")
                cmd = ["docker"]
                if socket != "local":
                    cmd += ["--host", docker_host]
                cmd += ["exec", "-it", container, "sh"]
                proc = subprocess.Popen(
                    cmd,
                    stdin=slave, stdout=slave, stderr=slave, close_fds=True,
                )
                os.close(slave)

                async def ws_to_proc():
                    try:
                        async for message in websocket:
                            data = message.encode() if isinstance(message, str) else message
                            try:
                                os.write(master, data)
                            except OSError:
                                break
                    except websockets.exceptions.ConnectionClosed:
                        pass

                async def proc_to_ws():
                    loop = asyncio.get_event_loop()
                    while True:
                        await asyncio.sleep(0.05)
                        r, _, _ = select.select([master], [], [], 0.1)
                        if r:
                            try:
                                data = os.read(master, 4096)
                                if not data:
                                    break
                                await websocket.send(data)
                            except (OSError, websockets.exceptions.ConnectionClosed):
                                break

                await asyncio.gather(ws_to_proc(), proc_to_ws())
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    os.close(master)
                except Exception:
                    pass

            async def ws_handler(websocket):
                try:
                    await terminal_handler(websocket)
                except Exception as e:
                    print("ws terminal error:", e, flush=True)

            async def ws_main():
                async with websockets.serve(ws_handler, "0.0.0.0", ws_port):
                    print(f"metrics-scout: websocket terminal on :{ws_port}", flush=True)
                    await asyncio.Future()  # run forever

            asyncio.run(ws_main())

        ws_thread = threading.Thread(target=_ws_runner, daemon=True)
        ws_thread.start()
    else:
        print("metrics-scout: websockets not installed — terminal disabled (pip install websockets)", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        app.stop.set()
        server.shutdown()


if __name__ == "__main__":
    main()
