from unittest.mock import MagicMock, patch
import pytest
from runner import config as cfg
from runner.sandbox import DockerSandboxExecutor


@pytest.fixture(scope="module")
def executor():
    return DockerSandboxExecutor()


def test_infinite_loop_timeout(executor):
    """Attack 1: Infinite CPU/time loop must be terminated at timeout limit."""
    code = """
import time
while True:
    time.sleep(0.02)
"""
    with patch.object(cfg, "EXECUTION_TIMEOUT_SECONDS", 2):
        res = executor.execute("adv-loop", "python", code)
    assert res.status == "timeout"
    assert res.exit_code in (124, 137)
    assert "Wall-clock timeout exceeded" in res.output


def test_oom_state_is_reported():
    """Verify the executor correctly reports Docker's OOM state."""
    client = MagicMock()
    container = MagicMock()

    client.containers.create.return_value = container
    container.logs.side_effect = [iter(()), b""]
    container.attrs = {
        "State": {
            "ExitCode": 137,
            "OOMKilled": True,
        }
    }

    executor = DockerSandboxExecutor(client=client)

    result = executor.execute(
        "oom-check",
        "python",
        "print('test')",
    )

    assert result.status == "oom"
    assert result.exit_code == 137
    assert "Out of Memory limit reached" in result.output


def test_container_security_limits_are_applied():
    """Verify Docker receives the required sandbox security settings."""
    client = MagicMock()
    container = MagicMock()

    client.containers.create.return_value = container
    container.logs.side_effect = [iter(()), b""]
    container.attrs = {
        "State": {
            "ExitCode": 0,
            "OOMKilled": False,
        }
    }

    executor = DockerSandboxExecutor(client=client)

    result = executor.execute(
        "security-check",
        "python",
        "print('ok')",
    )

    assert result.status == "completed"

    create_args = client.containers.create.call_args.kwargs

    assert create_args["pids_limit"] == cfg.PIDS_LIMIT
    assert create_args["network_mode"] == "none"
    assert create_args["read_only"] is True
    assert create_args["cap_drop"] == ["ALL"]
    assert create_args["security_opt"] == ["no-new-privileges:true"]
    assert create_args["user"] == "10001:10001"
    assert create_args["mem_limit"] == cfg.MEMORY_LIMIT
    assert create_args["memswap_limit"] == cfg.MEMSWAP_LIMIT


def test_output_flood_truncation(executor):
    """Attack 4: Massive stdout stream is capped at 64KB with notice."""
    code = """
print("X" * 150000)
"""
    res = executor.execute("adv-flood", "python", code)
    assert len(res.output) <= cfg.MAX_OUTPUT_BYTES + 200
    assert "[Output truncated at 64KB]" in res.output


def test_outbound_network_blocked(executor):
    """Attack 5: Outbound network calls fail immediately (network_mode=none)."""
    code = """
import socket
try:
    s = socket.create_connection(("1.1.1.1", 80), timeout=2)
    print("NETWORK_SUCCESS")
except OSError as e:
    print(f"NETWORK_BLOCKED_{type(e).__name__}")
"""
    res = executor.execute("adv-net", "python", code)
    assert "NETWORK_SUCCESS" not in res.output
    assert "NETWORK_BLOCKED" in res.output


def test_read_only_root_filesystem(executor):
    """Attack 6: Writes to root filesystem are denied."""
    code = """
try:
    with open("/etc/injected.txt", "w") as f:
        f.write("hacked")
    print("WRITE_SUCCESS")
except OSError as e:
    print(f"FS_BLOCKED_{type(e).__name__}")
"""
    res = executor.execute("adv-fs", "python", code)
    assert "WRITE_SUCCESS" not in res.output
    assert "FS_BLOCKED" in res.output


def test_no_secret_environment_leakage(executor):
    """Attack 7: Secrets and credentials are not present in container environment."""
    code = """
import os
suspicious = [
    k for k in os.environ
    if any(s in k.lower() for s in ["secret", "token", "password", "postgres", "django", "redis", "database"])
]
print("SUSPICIOUS_VARS:", suspicious)
"""
    res = executor.execute("adv-env", "python", code)
    assert "SUSPICIOUS_VARS: []" in res.output


def test_docker_socket_not_exposed(executor):
    """Attack 8: Host Docker daemon socket is inaccessible from inside sandbox."""
    code = """
import os
sock_exists = os.path.exists("/var/run/docker.sock")
print("DOCKER_SOCKET_FOUND:", sock_exists)
"""
    res = executor.execute("adv-sock", "python", code)
    assert "DOCKER_SOCKET_FOUND: False" in res.output
