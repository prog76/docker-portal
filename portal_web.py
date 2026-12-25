"""Resolve explicit Docker Portal web labels and migration defaults."""
import json
from pathlib import Path

_DEFAULTS = Path(__file__).with_name("web-endpoints.json")
try:
    DEFAULTS = json.loads(_DEFAULTS.read_text())
except FileNotFoundError:
    DEFAULTS = {}


def _endpoint(name, port, path, host):
    try:
        port = int(port)
    except (ValueError, TypeError):
        return None
    if not 1 <= port <= 65535 or not host:
        return None
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return None
    return {"name": str(name), "port": port, "path": path, "host": host}


def resolve_web_endpoints(container, ingress_host):
    labels = container.get("labels") or {}
    if labels.get("docker-portal.web.enabled", "").lower() == "false":
        return []
    port = labels.get("docker-portal.web.port")
    if port:
        try:
            internal = int(port)
        except (ValueError, TypeError):
            return []
        bindings = [p for p in container.get("ports", [])
                    if p.get("container") == internal and p.get("proto") == "tcp" and p.get("host_port")]
        host_port = bindings[0]["host_port"] if bindings else (
            internal if container.get("network_mode") == "host" else None)
        ep = _endpoint(labels.get("docker-portal.web.name") or container["name"],
                       host_port, labels.get("docker-portal.web.path") or "/", ingress_host)
        return [ep] if ep else []
    # Existing containers acquire new Compose labels at their next recreation.
    key = container.get("docker_host_label", "local") + "/" + container["name"]
    published = {p.get("host_port") for p in container.get("ports", []) if p.get("proto") == "tcp"}
    out = []
    for item in DEFAULTS.get(key, []):
        ep = _endpoint(item.get("name") or container["name"], item.get("port"),
                       item.get("path") or "/", ingress_host)
        if ep and ep["port"] in published:
            out.append(ep)
    return out
