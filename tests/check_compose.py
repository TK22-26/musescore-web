#!/usr/bin/env python3
"""Check that the published Compose file keeps its security properties.

Runs `docker compose config` on compose.yaml and verifies that:

* the configuration is rejected when MUSESCORE_PASSWORD is not set,
* the port is published on 127.0.0.1 only by default, on MUSESCORE_BIND alone
  when set (a local network deployment); 3001 by default, MUSESCORE_PORT when set,
* the streaming WebSocket is limited to the page's own origin by default, and
  to MUSESCORE_ORIGIN when set, never opened to any origin,
* the per-tab instance settings default to exactly the image's own defaults
  (the ENV block of the Dockerfile) and pass the values set in .env through,
* the container is given time to close every MuseScore when it stops,
* the service is not privileged, uses no host networking, PID or IPC
  namespace, adds no capabilities and mounts neither the Docker socket nor
  broad host paths,
* the documented bind mounts for /config and /scores are present,
* no fixed container name stops several instances from running on one host.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ALLOWED_TARGETS = {"/config", "/scores"}
PASSWORD = "check-compose-only"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = "3001"
INSTANCE_SETTINGS = ("MUSESCORE_MAX_INSTANCES", "MUSESCORE_SPARE_INSTANCES", "MUSESCORE_DETACHED_GRACE",
                     "MUSESCORE_INSTANCE_MEMORY_MB")
INSTANCE_OVERRIDES = {"MUSESCORE_MAX_INSTANCES": "7", "MUSESCORE_SPARE_INSTANCES": "0",
                      "MUSESCORE_DETACHED_GRACE": "2h", "MUSESCORE_INSTANCE_MEMORY_MB": "2048"}
# the instances' own stop takes up to 40 s (svc-musescore-sessions/timeout-down)
MIN_STOP_GRACE_SECONDS = 45
DURATION = re.compile(r"^(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?$")
# (settings, expected host address and published port, expected SELKIES_ALLOWED_ORIGINS, expected
# instance settings or None for the image's defaults)
CASES = (
    ({}, DEFAULT_BIND, DEFAULT_PORT, "", None),
    ({"MUSESCORE_BIND": "", "MUSESCORE_PORT": ""}, DEFAULT_BIND, DEFAULT_PORT, "", None),
    ({"MUSESCORE_BIND": "192.168.1.20", "MUSESCORE_PORT": "3105", "MUSESCORE_ORIGIN": "https://music.example.org",
      **INSTANCE_OVERRIDES},
     "192.168.1.20", "3105", "https://music.example.org", INSTANCE_OVERRIDES),
)


def image_defaults(dockerfile: Path) -> dict[str, str]:
    """KEY=VALUE pairs of the runtime image's ENV instruction."""
    lines = dockerfile.read_text(encoding="utf-8").splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "ENV \\"]
    if len(starts) != 1:
        raise SystemExit(f"check_compose: expected exactly one multi-line ENV instruction in {dockerfile}")
    values: dict[str, str] = {}
    for line in lines[starts[0] + 1:]:
        entry = line.strip().removesuffix("\\").strip()
        key, sep, value = entry.partition("=")
        if not sep:
            raise SystemExit(f"check_compose: cannot read ENV entry {line!r} in {dockerfile}")
        values[key] = value.strip('"')
        if not line.rstrip().endswith("\\"):
            break
    return values


def compose_config(project_dir: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "--project-directory", str(project_dir), "-f", str(project_dir / "compose.yaml"),
         "config", "--format", "json"],
        capture_output=True, text=True, env=env, check=False)


def main() -> int:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "compose.yaml").resolve()
    dockerfile = Path(sys.argv[2] if len(sys.argv) > 2 else "Dockerfile").resolve()
    defaults = image_defaults(dockerfile)
    missing = [key for key in INSTANCE_SETTINGS if key not in defaults]
    if missing:
        raise SystemExit(f"check_compose: the image sets no default for {missing} in {dockerfile}")
    image_instance_settings = {key: defaults[key] for key in INSTANCE_SETTINGS}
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

        for settings, bind, port, origins, instance_settings in CASES:
            env = {**base_env, "MUSESCORE_PASSWORD": PASSWORD, **settings}
            result = compose_config(project, env)
            if result.returncode != 0:
                print(result.stderr, file=sys.stderr)
                failures.append(f"compose config failed with {settings or 'only the password'}")
                continue
            failures += check_config(json.loads(result.stdout), bind, port, origins,
                                     instance_settings or image_instance_settings)

    if failures:
        for failure in failures:
            print(f"check_compose: FAIL: {failure}", file=sys.stderr)
        return 1
    print("check_compose: OK (password required, port on loopback unless MUSESCORE_BIND names an address, "
          "same-origin streaming by default, "
          "instance settings default to the image's, stop grace period, no privileged features, "
          "no fixed container name)")
    return 0


def seconds(duration: str) -> int | None:
    match = DURATION.match(duration)
    if not duration or match is None:
        return None
    return int(match["m"] or 0) * 60 + int(match["s"] or 0)


def check_config(config: dict, expected_bind: str, expected_port: str, expected_origins: str,
                 expected_instances: dict[str, str]) -> list[str]:
    failures: list[str] = []
    services = config.get("services", {})
    if set(services) != {"musescore"}:
        failures.append(f"expected exactly one service 'musescore', found {sorted(services)}")
    for name, service in services.items():
        ports = service.get("ports", [])
        if len(ports) != 1:
            failures.append(f"{name}: expected one published port, found {ports}")
        for port in ports:
            if port.get("host_ip") != expected_bind:
                failures.append(f"{name}: port {port} is not published on {expected_bind} alone")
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
        if "SELKIES_ENABLE_SHARING" in environment:
            failures.append(f"{name}: SELKIES_ENABLE_SHARING is set; every tab has its own MuseScore")
        for key, value in expected_instances.items():
            if environment.get(key) != value:
                failures.append(f"{name}: {key} is {environment.get(key)!r}, expected {value!r}")
        grace = seconds(str(service.get("stop_grace_period", "")))
        if grace is None or grace < MIN_STOP_GRACE_SECONDS:
            failures.append(f"{name}: stop_grace_period is {service.get('stop_grace_period')!r}, "
                            f"expected at least {MIN_STOP_GRACE_SECONDS}s")
    return failures


if __name__ == "__main__":
    sys.exit(main())
