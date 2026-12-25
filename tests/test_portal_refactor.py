import unittest
from unittest.mock import patch, MagicMock
from portal_web import resolve_web_endpoints
from portal_lifecycle import execute_lifecycle


class WebTests(unittest.TestCase):
    def test_explicit_label_maps_container_to_host_port(self):
        c = {"name": "app", "labels": {"docker-portal.web.port": "8080",
             "docker-portal.web.name": "App", "docker-portal.web.path": "/ui"},
             "ports": [{"container": 8080, "proto": "tcp", "host_port": 18080}]}
        self.assertEqual(resolve_web_endpoints(c, "host"),
                         [{"name": "App", "port": 18080, "path": "/ui", "host": "host"}])

    def test_unlabeled_non_web_is_not_inferred_from_ports(self):
        c = {"name": "worker", "docker_host_label": "private",
             "ports": [{"container": 8000, "proto": "tcp", "host_port": 8000}]}
        self.assertEqual(resolve_web_endpoints(c, "host"), [])

    def test_default_and_disable(self):
        c = {"name": "planner-demo-host", "docker_host_label": "private",
             "ports": [{"container": 5274, "proto": "tcp", "host_port": 5274}]}
        self.assertEqual(len(resolve_web_endpoints(c, "host")), 2)
        c["labels"] = {"docker-portal.web.enabled": "false"}
        self.assertEqual(resolve_web_endpoints(c, "host"), [])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        import threading
        self.app = MagicMock()
        self.app.lock = threading.Lock()
        self.app.lifecycle_lock = threading.Lock()
        self.app.inventory_lock = threading.Lock()
        self.app.lifecycle_pending = set()
        self.app.socket_to_host = {"private": "unix:///var/run/docker.sock"}

    def test_unknown_socket_and_invalid_name(self):
        self.assertEqual(execute_lifecycle(self.app, "other", "app", "start")[0], 404)
        self.assertEqual(execute_lifecycle(self.app, "private", "--bad", "start")[0], 400)

    @patch("portal_lifecycle.subprocess.run")
    def test_success_and_invalidation(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = "app"
        self.assertEqual(execute_lifecycle(self.app, "private", "app", "restart")[0], 200)
        self.assertEqual(self.app.inventory_time, 0)
        self.assertFalse(self.app.lifecycle_pending)
        self.assertIn("restart", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
