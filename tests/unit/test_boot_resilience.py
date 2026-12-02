"""Unit tests for monolith boot resilience, stale bridge cleanup, and Tailscale fixes."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CLEANUP_SCRIPT = REPO_ROOT / "files" / "homelab-cleanup-stale-bridges.sh"
PREFLIGHT_TEMPLATE = REPO_ROOT / "templates" / "homelab-docker-preflight.sh.j2"
DROPIN_TEMPLATE = REPO_ROOT / "templates" / "docker-storage-dropin.conf.j2"
ENSURE_SCRIPT_TEMPLATE = (
    REPO_ROOT / "templates" / "homelab-ensure-containers.sh.j2"
)
ENSURE_SERVICE_TEMPLATE = (
    REPO_ROOT / "templates" / "homelab-containers-ensure.service.j2"
)


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _render_template(template_path: Path, context: dict) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(template_path.parent)),
        keep_trailing_newline=True,
    )
    return env.get_template(template_path.name).render(**context)


def _create_bridge_mocks(
    bin_dir: Path,
    log_file: Path,
    *,
    docker_networks: list[str] | None,
    bridges: list[str],
    bridges_with_ports: set[str] | None = None,
    iptables_rules: list[str] | None = None,
    dockerd_running: bool = True,
) -> None:
    bridges_with_ports = bridges_with_ports or set()
    iptables_rules = iptables_rules or []

    # Fake ip command
    ip_lines = [f"{i+10}: {br}: <NO-CARRIER,BROADCAST,MULTICAST,UP> mtu 1500" for i, br in enumerate(bridges)]
    master_checks = "\n".join(
        f'  "{br}") echo "1192: veth0@if2: <UP> master {br}" ;;'
        for br in sorted(bridges_with_ports)
    )
    _write_exec(
        bin_dir / "ip",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "-o" && "$2" == "link" && "$3" == "show" && "$4" == "type" && "$5" == "bridge" ]]; then
  cat <<'EOF'
{chr(10).join(ip_lines)}
EOF
  exit 0
fi
if [[ "$1" == "-o" && "$2" == "link" && "$3" == "show" && "$4" == "master" ]]; then
  case "$5" in
{master_checks}
    *) exit 0 ;;
  esac
  exit 0
fi
if [[ "$1" == "link" && "$2" == "delete" ]]; then
  echo "ip $*" >> "{log_file}"
  exit 0
fi
echo "unexpected ip args: $*" >&2
exit 1
""",
    )

    # Fake docker command
    if docker_networks is None:
        docker_body = "#!/usr/bin/env bash\nexit 1\n"
    else:
        docker_body = f"""#!/usr/bin/env bash
if [[ "$1" == "network" && "$2" == "ls" ]]; then
  cat <<'EOF'
{chr(10).join(docker_networks)}
EOF
  exit 0
fi
exit 1
"""
    _write_exec(bin_dir / "docker", docker_body)

    # Fake iptables command
    _write_exec(
        bin_dir / "iptables",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "-t" && "$2" == "nat" && "$3" == "-S" && "$4" == "POSTROUTING" ]]; then
  cat <<'EOF'
{chr(10).join(iptables_rules)}
EOF
  exit 0
fi
if [[ "$1" == "-t" && "$2" == "nat" && "$3" == "-D" ]]; then
  echo "iptables $*" >> "{log_file}"
  exit 0
fi
exit 0
""",
    )

    # Fake pgrep command
    _write_exec(
        bin_dir / "pgrep",
        f"#!/usr/bin/env bash\nexit {0 if dockerd_running else 1}\n",
    )


def _run_with_mock_path(
    cmd: list[str], bin_dir: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)


def test_cleanup_removes_orphaned_bridge_and_stale_iptables_rule(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "actions.log"

    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=[
            "851d9b19092d7e63b71c6628cf249c9b6503995823c59819e720b0fedb2f0360",
            "151918a7e7035d9bee5021330082535ebb12675c6bdf3b0b3c82844b26485547",
        ],
        bridges=["docker0", "br-9b8b9250195b", "br-851d9b19092d", "br-151918a7e703"],
        bridges_with_ports={"br-851d9b19092d", "br-151918a7e703"},
        iptables_rules=[
            "-P POSTROUTING ACCEPT",
            "-A POSTROUTING -s 172.18.0.0/16 ! -o br-851d9b19092d -j MASQUERADE",
            "-A POSTROUTING -s 172.18.0.0/16 ! -o br-9b8b9250195b -j MASQUERADE",
        ],
    )

    res = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT)], bin_dir)
    assert res.returncode == 0, res.stderr
    assert "REMOVED_BRIDGE=br-9b8b9250195b" in res.stdout
    assert "REMOVED_IPTABLES=POSTROUTING -s 172.18.0.0/16 ! -o br-9b8b9250195b -j MASQUERADE" in res.stdout
    assert "br-851d9b19092d" not in res.stdout

    actions = log_file.read_text(encoding="utf-8").splitlines()
    assert actions == [
        "iptables -t nat -D POSTROUTING -s 172.18.0.0/16 ! -o br-9b8b9250195b -j MASQUERADE",
        "ip link delete br-9b8b9250195b",
    ]


def test_cleanup_skips_orphaned_bridge_with_enslaved_ports(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "actions.log"

    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=["851d9b19092d7e63b71c6628cf249c9b6503995823c59819e720b0fedb2f0360"],
        bridges=["br-9b8b9250195b", "br-851d9b19092d"],
        bridges_with_ports={"br-9b8b9250195b", "br-851d9b19092d"},
    )

    res = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT)], bin_dir)
    assert res.returncode == 0
    assert "SKIPPED_BRIDGE_IN_USE=br-9b8b9250195b" in res.stdout
    assert "NO_STALE_BRIDGES" in res.stdout
    assert not log_file.exists()


def test_cleanup_dry_run_makes_no_changes(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "actions.log"

    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=["851d9b19092d7e63b71c6628cf249c9b6503995823c59819e720b0fedb2f0360"],
        bridges=["br-9b8b9250195b", "br-851d9b19092d"],
        iptables_rules=[
            "-A POSTROUTING -s 172.18.0.0/16 ! -o br-9b8b9250195b -j MASQUERADE",
        ],
    )

    res = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT), "--dry-run"], bin_dir)
    assert res.returncode == 0
    assert "WOULD_REMOVE_BRIDGE=br-9b8b9250195b" in res.stdout
    assert "WOULD_REMOVE_IPTABLES=" in res.stdout
    assert not log_file.exists()


def test_cleanup_daemon_stopped_mode_and_safety_downgrade(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "actions.log"

    # When dockerd IS running, --daemon-stopped downgrades to live mode and spares active bridges.
    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=["851d9b19092d7e63b71c6628cf249c9b6503995823c59819e720b0fedb2f0360"],
        bridges=["br-851d9b19092d"],
        dockerd_running=True,
    )
    res_live = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT), "--daemon-stopped"], bin_dir)
    assert res_live.returncode == 0
    assert "NO_STALE_BRIDGES" in res_live.stdout
    assert not log_file.exists()

    # When dockerd is actually stopped, zero-port br-* bridges are cleaned cleanly.
    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=None,
        bridges=["br-9b8b9250195b"],
        dockerd_running=False,
    )
    res_stopped = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT), "--daemon-stopped"], bin_dir)
    assert res_stopped.returncode == 0
    assert "REMOVED_BRIDGE=br-9b8b9250195b" in res_stopped.stdout


def test_cleanup_fail_safe_when_docker_unreachable(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "actions.log"

    _create_bridge_mocks(
        bin_dir,
        log_file,
        docker_networks=None,
        bridges=["br-9b8b9250195b"],
        dockerd_running=True,
    )

    res = _run_with_mock_path(["bash", str(CLEANUP_SCRIPT)], bin_dir)
    assert res.returncode == 0
    assert "NO_STALE_BRIDGES" in res.stdout
    assert not log_file.exists()


def test_docker_preflight_fails_closed_when_wrong_uuid(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    script_path = tmp_path / "preflight.sh"
    rendered = _render_template(
        PREFLIGHT_TEMPLATE,
        {
            "docker_data_mount_path": "/var/lib/docker",
            "ollama_storage_mount_path": "/mnt/ollama_storage",
            "docker_data_uuid": {"stdout": "49dad3d7-2255-4c2b-b7a5-fea58342bf2e"},
        },
    )
    _write_exec(script_path, rendered)

    # Simulate /var/lib/docker mounted (or not) on the wrong root UUID
    _write_exec(bin_dir / "mountpoint", "#!/usr/bin/env bash\nexit 0\n")
    _write_exec(
        bin_dir / "findmnt",
        "#!/usr/bin/env bash\necho f8b65f87-5399-405d-a272-9d329adbfbda\n",
    )
    _write_exec(bin_dir / "mount", "#!/usr/bin/env bash\nexit 32\n")
    _write_exec(bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n")

    res = _run_with_mock_path(
        ["bash", str(script_path)],
        bin_dir,
        extra_env={"HOMELAB_PREFLIGHT_RETRIES": "2", "HOMELAB_PREFLIGHT_DELAY": "0"},
    )
    assert res.returncode == 1
    assert "refusing to start Docker onto root filesystem" in res.stderr


def test_docker_preflight_retries_and_succeeds_after_mount(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_file = tmp_path / "mounted"

    script_path = tmp_path / "preflight.sh"
    rendered = _render_template(
        PREFLIGHT_TEMPLATE,
        {
            "docker_data_mount_path": "/var/lib/docker",
            "ollama_storage_mount_path": "/mnt/ollama_storage",
            "docker_data_uuid": {"stdout": "49dad3d7-2255-4c2b-b7a5-fea58342bf2e"},
        },
    )
    _write_exec(script_path, rendered)

    _write_exec(
        bin_dir / "mountpoint",
        f'#!/usr/bin/env bash\n[[ -f "{state_file}" ]]\n',
    )
    _write_exec(
        bin_dir / "findmnt",
        f"""#!/usr/bin/env bash
if [[ -f "{state_file}" ]]; then
  echo 49dad3d7-2255-4c2b-b7a5-fea58342bf2e
else
  echo f8b65f87-5399-405d-a272-9d329adbfbda
fi
""",
    )
    _write_exec(
        bin_dir / "mount",
        f'#!/usr/bin/env bash\ntouch "{state_file}"\nexit 0\n',
    )
    _write_exec(bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n")

    res = _run_with_mock_path(
        ["bash", str(script_path)],
        bin_dir,
        extra_env={"HOMELAB_PREFLIGHT_RETRIES": "3", "HOMELAB_PREFLIGHT_DELAY": "0"},
    )
    assert res.returncode == 0, res.stderr


def test_rendered_scripts_and_systemd_units_syntax(tmp_path: Path) -> None:
    assert subprocess.run(["bash", "-n", str(CLEANUP_SCRIPT)], check=False).returncode == 0

    preflight = _render_template(
        PREFLIGHT_TEMPLATE,
        {
            "docker_data_mount_path": "/var/lib/docker",
            "ollama_storage_mount_path": "/mnt/ollama_storage",
            "docker_data_uuid": {"stdout": "49dad3d7-2255-4c2b-b7a5-fea58342bf2e"},
        },
    )
    preflight_path = tmp_path / "preflight.sh"
    preflight_path.write_text(preflight, encoding="utf-8")
    assert subprocess.run(["bash", "-n", str(preflight_path)], check=False).returncode == 0

    ensure_sh = _render_template(
        ENSURE_SCRIPT_TEMPLATE,
        {"local_domain": "chadbartel.duckdns.org", "monolith_ip": "192.168.1.17"},
    )
    ensure_path = tmp_path / "ensure.sh"
    ensure_path.write_text(ensure_sh, encoding="utf-8")
    assert subprocess.run(["bash", "-n", str(ensure_path)], check=False).returncode == 0
    for expected_container in ("pihole", "proxy", "kokoro-fastapi", "trading-lab-app", "trading-lab-db"):
        assert expected_container in ensure_sh

    dropin = _render_template(
        DROPIN_TEMPLATE,
        {
            "docker_data_mount_path": "/var/lib/docker",
            "ollama_storage_mount_path": "/mnt/ollama_storage",
        },
    )
    assert "Requires=var-lib-docker.mount mnt-ollama_storage.mount" in dropin
    assert "RequiresMountsFor=/var/lib/docker /mnt/ollama_storage" in dropin
    assert "ExecStartPre=/usr/local/sbin/homelab-docker-preflight.sh" in dropin

    service = _render_template(ENSURE_SERVICE_TEMPLATE, {})
    assert "Requires=docker.service var-lib-docker.mount mnt-ollama_storage.mount" in service


def test_systemd_fstab_generator_bind_mount_ordering(tmp_path: Path) -> None:
    generator = shutil.which(
        "systemd-fstab-generator",
        path="/usr/lib/systemd/system-generators:/lib/systemd/system-generators",
    )
    if not generator:
        pytest.skip("systemd-fstab-generator not available")

    fstab = tmp_path / "fstab"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    fstab.write_text(
        "/var/lib/docker /mnt/ollama_storage none bind,nofail,x-systemd.requires-mounts-for=/var/lib/docker 0 0\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["SYSTEMD_FSTAB"] = str(fstab)
    res = subprocess.run(
        [generator, str(out_dir), str(out_dir), str(out_dir)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    unit_file = out_dir / "mnt-ollama_storage.mount"
    assert unit_file.exists()
    content = unit_file.read_text(encoding="utf-8")
    assert "RequiresMountsFor=/var/lib/docker" in content
    assert "What=/var/lib/docker" in content
    assert "Type=none" in content


def test_repo_config_invariants_for_tailscale_portainer_and_mounts() -> None:
    monolith_vars = yaml.safe_load(
        (REPO_ROOT / "group_vars" / "monolith.yml").read_text(encoding="utf-8")
    )
    assert monolith_vars["enable_ipv4_forwarding"] is True
    assert monolith_vars["enable_ipv6_forwarding"] is True
    assert monolith_vars["ollama_storage_mount_path"] == "/mnt/ollama_storage"

    portainer_tasks = (REPO_ROOT / "tasks" / "portainer.yml").read_text(encoding="utf-8")
    assert "/tmp/docker-stacks" not in portainer_tasks
    assert "/opt/docker-stacks" in portainer_tasks

    ssd_tasks = (REPO_ROOT / "tasks" / "ssd_media_drive.yml").read_text(encoding="utf-8")
    assert "defaults,nofail" in ssd_tasks

    # Verify Tailscale route idempotency expression handles exit node routes
    env = jinja2.Environment()
    env.filters["bool"] = bool
    expr = (
        "{{ ((tailscale_advertise_routes.split(',') | map('trim') | reject('equalto', '') | list)"
        " + (['0.0.0.0/0', '::/0'] if (tailscale_advertise_exit_node | default(false) | bool) else []))"
        " | unique | sort }}"
    )
    rendered = env.from_string(expr).render(
        tailscale_advertise_routes="192.168.1.0/24",
        tailscale_advertise_exit_node=True,
    )
    assert rendered == "['0.0.0.0/0', '192.168.1.0/24', '::/0']"
