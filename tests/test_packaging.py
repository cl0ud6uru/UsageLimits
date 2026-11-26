import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class ImageTests(unittest.TestCase):
    def test_build_context_and_copy_allow_only_runtime_files(self):
        runtime = {
            "usagelimits/" + module + ".py"
            for module in ("__init__", "__main__", "auth", "codex", "organization", "protocol", "server")
        }
        ignore = (ROOT / ".dockerignore").read_text().splitlines()
        self.assertEqual(ignore[:3], ["**", "!usagelimits/", "usagelimits/**"])
        self.assertEqual(set(ignore[3:]), {"!" + path for path in runtime})
        recipe = (ROOT / "Dockerfile").read_text().replace("\\\n", " ")
        copies = [shlex.split(line) for line in recipe.splitlines() if line.startswith("COPY ")]
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0][1], "--chmod=0444")
        self.assertEqual(set(copies[0][2:-1]), runtime)
        self.assertEqual(copies[0][-1], "/app/usagelimits/")
        self.assertIn("USER 10001:10001", recipe.splitlines())
        self.assertIn('CMD ["python", "-m", "usagelimits"]', recipe.splitlines())


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI required for manifest validation")
class ComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix=".packaging-test-", dir=ROOT)
        cls.addClassCleanup(temp.cleanup)
        scratch = Path(temp.name)
        cls.agents = scratch / "fixture-agents"
        cls.agents.write_text("{}\n")
        env_file = scratch / "empty.env"
        env_file.touch()
        client = scratch / "client"
        client.mkdir()
        cls.env = {"PATH": os.environ["PATH"], "DOCKER_CONFIG": str(client), "COMPOSE_DISABLE_ENV_FILE": "1"}
        cls.command = [
            "docker", "compose", "--env-file", str(env_file), "--project-name", "packaging-test",
            "-f", str(ROOT / "compose.yaml"), "config", "--format", "json",
        ]
        result = cls.render(USAGELIMITS_AGENTS_SOURCE=str(cls.agents))
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.config = json.loads(result.stdout)
        cls.service = cls.config["services"]["usagelimits"]

    @classmethod
    def render(cls, **variables):
        return subprocess.run(cls.command, env={**cls.env, **variables}, cwd=ROOT,
                              capture_output=True, text=True, timeout=10)

    def test_agents_file_is_required_and_is_the_only_base_mount(self):
        result = self.render()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("USAGELIMITS_AGENTS_SOURCE", result.stderr)
        self.assertEqual(set(self.config["secrets"]), {"agents"})
        self.assertEqual(self.config["secrets"]["agents"]["file"], str(self.agents))
        mounts = self.service["secrets"]
        self.assertEqual([mount["source"] for mount in mounts], ["agents"])
        self.assertIn(mounts[0].get("target", "agents"), ("agents", "/run/secrets/agents"))
        self.assertFalse(self.service.get("volumes"))
        self.assertFalse(self.service.get("configs"))
        self.assertEqual(self.service["environment"], {
            "USAGELIMITS_AGENTS_FILE": "/run/secrets/agents", "USAGELIMITS_BIND": "0.0.0.0"
        })

    def test_loopback_port_and_container_limits(self):
        self.assertEqual(set(self.config["services"]), {"usagelimits"})
        port, = self.service["ports"]
        self.assertEqual((port["host_ip"], int(port["published"]), port["target"], port["protocol"]),
                         ("127.0.0.1", 8765, 8765, "tcp"))
        self.assertEqual(self.service["user"], "10001:10001")
        self.assertTrue(self.service["read_only"])
        self.assertEqual(self.service["cap_drop"], ["ALL"])
        self.assertIn("no-new-privileges:true", self.service["security_opt"])
        self.assertGreater(int(self.service["mem_limit"]), 0)
        self.assertGreater(float(self.service["cpus"]), 0)
        self.assertGreater(self.service["pids_limit"], 0)

    def test_health_probe_sends_exact_host_and_checks_status(self):
        *launcher, probe = self.service["healthcheck"]["test"]
        self.assertEqual(launcher, ["CMD", "python", "-c"])
        for status, expected in ((200, 0), (403, 1), (503, 1)):
            with self.subTest(status=status), patch("http.client.HTTPConnection") as connect:
                conn = connect.return_value
                conn.getresponse.return_value.status = status
                with self.assertRaises(SystemExit) as stopped:
                    exec(probe, {})
                self.assertEqual(stopped.exception.code, expected)
                self.assertEqual(connect.call_args.args, ("127.0.0.1", 8765))
                conn.request.assert_called_once_with("GET", "/healthz", headers={"Host": "127.0.0.1:8765"})

    def test_uid_and_gid_may_match_owned_hosts_files(self):
        result = self.render(USAGELIMITS_AGENTS_SOURCE=str(self.agents),
                             USAGELIMITS_UID="12345", USAGELIMITS_GID="23456")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["services"]["usagelimits"]["user"], "12345:23456")
