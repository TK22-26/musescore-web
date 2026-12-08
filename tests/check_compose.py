#!/usr/bin/env python3
"""Check that the published Compose file keeps its security properties.

Runs `docker compose config` on compose.yaml and verifies that:

* the configuration is rejected when MUSESCORE_PASSWORD is not set,
* the published port is bound to 127.0.0.1 only: 3001 by default, MUSESCORE_PORT
  when set,
* the streaming WebSocket is limited to the page's own origin by default, and
  to MUSESCORE_ORIGIN when set, never opened to any origin,
* the service is not privileged, uses no host networking, PID or IPC
  namespace, adds no capabilities and mounts neither the Docker socket nor
  broad host paths,
* the documented bind mounts for /config and /scores are present,
* no fixed container name stops several instances from running on one host.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ALLOWED_TARGETS = {"/config", "/scores"}
PASSWORD = "check-compose-only"
DEFAULT_PORT = "3001"
# (settings, expected published port, expected SELKIES_ALLOWED_ORIGINS)
CASES = (
    ({}, DEFAULT_PORT, ""),
    ({"MUSESCORE_PORT": "3105", "MUSESCORE_ORIGIN": "https://music.example.org"}, "3105", "https://music.example.org"),
)


def compose_config(project_dir: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "--project-directory", str(project_dir), "-f", str(project_dir / "compose.yaml"),
         "config", "--format", "json"],
        capture_output=True, text=True, env=env, check=False)


def main() -> int:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "compose.yaml").resolve()
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        (project / "compose.yaml").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        base_env = {k: v for k, v in os.environ.items() if not k.startswith("MUSESCORE_")}

        result = compose_config(project, base_env)
        if result.returncode == 0:
            failures.append("compose config succeeded without MUSESCORE_PASSWORD")
        elif "MUSESCORE_PASSWORD" not in result.stderr:
            failures.append(f"missing-password error does not name MUSESCORE_PASSWORD: {result.stderr.strip()}")

        for settings, port, origins in CASES:
            env = {**base_env, "MUSESCORE_PASSWORD": PASSWORD, **settings}
            result = compose_config(project, env)
            if result.returncode != 0:
                print(result.stderr, file=sys.stderr)
                failures.append(f"compose config failed with {settings or 'only the password'}")
                continue
            failures += check_config(json.loads(result.stdout), port, origins)

    if failures:
        for failure in failures:
            print(f"check_compose: FAIL: {failure}", file=sys.stderr)
        return 1
    print("check_compose: OK (password required, loopback-only port, same-origin streaming by default, "
          "no privileged features, no fixed container name)")
    return 0


def check_config(config: dict, expected_port: str, expected_origins: str) -> list[str]:
    failures: list[str] = []
    services = config.get("services", {})
    if set(services) != {"musescore"}:
        failures.append(f"expected exactly one service 'musescore', found {sorted(services)}")
    for name, service in services.items():
        ports = service.get("ports", [])
        if len(ports) != 1:
            failures.append(f"{name}: expected one published port, found {ports}")
        for port in ports:
            if port.get("host_ip") != "127.0.0.1":
                failures.append(f"{name}: port {port} is not bound to 127.0.0.1")
            if str(port.get("published")) != expected_port or port.get("target") != 3001:
                failures.append(f"{name}: port {port} is not {expected_port} -> 3001")
        if "container_name" in service:
            failures.append(f"{name}: container_name {service['container_name']!r} prevents several instances per host")
        if service.get("privileged"):
            failures.append(f"{name}: privileged mode enabled")
        for key in ("network_mode", "pid", "ipc", "userns_mode"):
            if service.get(key) in ("host",):
                failures.append(f"{name}: {key}: host")
        if service.get("cap_add"):
            failures.append(f"{name}: cap_add {service['cap_add']}")
        if service.get("devices"):
            failures.append(f"{name}: devices {service['devices']}")
        if "user" in service:
            failures.append(f"{name}: 'user' overrides the base image init; use PUID/PGID instead")
        targets = set()
        for volume in service.get("volumes", []):
            src, target = str(volume.get("source", "")), volume.get("target")
            targets.add(target)
            if "docker.sock" in src or "docker.sock" in str(target):
                failures.append(f"{name}: mounts the Docker socket")
            if target not in ALLOWED_TARGETS:
                failures.append(f"{name}: unexpected mount target {target}")
            if src in ("/", "/home", "/root", "/etc", "/var"):
                failures.append(f"{name}: mounts broad host path {src}")
        if targets != ALLOWED_TARGETS:
            failures.append(f"{name}: expected mounts {sorted(ALLOWED_TARGETS)}, found {sorted(t for t in targets if t)}")
        environment = service.get("environment", {})
        if environment.get("PASSWORD") != PASSWORD:
            failures.append(f"{name}: PASSWORD is not passed to the container")
        # the base image opens the WebSocket to any origin ('*'); compose must always override it
        if environment.get("SELKIES_ALLOWED_ORIGINS") != expected_origins:
            failures.append(f"{name}: SELKIES_ALLOWED_ORIGINS is {environment.get('SELKIES_ALLOWED_ORIGINS')!r}, "
                            f"expected {expected_origins!r}")
    return failures


if __name__ == "__main__":
    sys.exit(main())
