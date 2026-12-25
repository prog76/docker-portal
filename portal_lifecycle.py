"""Container lifecycle actions, separate from metrics collection."""
import re
import subprocess


def execute_lifecycle(app, socket, container, action):
    if action not in ("start", "stop", "restart"):
        return 400, "Invalid action"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container):
        return 400, "Invalid container name"
    with app.lock:
        host = app.socket_to_host.get(socket)
    if not host:
        return 404, "Unknown Docker socket"
    key = (socket, container)
    with app.lifecycle_lock:
        if key in app.lifecycle_pending:
            return 409, "A lifecycle action is already running"
        app.lifecycle_pending.add(key)
    try:
        cmd = ["docker", "--host", host, action, "--", container]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if result.returncode:
            return 500, (result.stderr or result.stdout or "Docker action failed")[:1000]
        return 200, result.stdout
    except subprocess.TimeoutExpired:
        return 504, "Docker action timed out; outcome unknown. Refresh before retrying."
    except OSError as exc:
        return 500, str(exc)
    finally:
        with app.inventory_lock:
            app.inventory_time = 0.0
        with app.lifecycle_lock:
            app.lifecycle_pending.discard(key)
