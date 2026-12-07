"""End-to-end tests against real Lima VMs (opt-in: `pytest -m lima`, slow).

They build dev-base if it is missing, create dev-limaaitest-* VMs from a
fixture compose project (a `build:` service with a named volume) and delete
them afterwards. The CLI runs under `script` because `new` and `destroy`
prompt, and prompts need a terminal. A dev-base built by lima-ai 0.11 or
earlier mounts the backups folder at the old path; the first test says so
and asks for `lima-ai base --rebuild` instead of failing later in verify-base.
"""

import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

from lima_ai.config import load_config
from lima_ai.render import GUEST_BACKUPS

pytestmark = pytest.mark.lima

FIXTURE = Path(__file__).parent / "fixture"
PROJECT = "limaaitest"
INSTANCES = [f"dev-{PROJECT}-a", f"dev-{PROJECT}-b"]
# click's confirmations: destroy's [y/N] and new's shell offer [Y/n].
PROMPT = re.compile(r"\[(y/N|Y/n)\]")


class Lab:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.developer = root / "Developer"
        self.home = root / "home"
        self.backups_dir = load_config().backups_dir
        self.build_id = uuid.uuid4().hex
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LIMA_HOME": os.environ.get("LIMA_HOME", str(Path.home() / ".lima")),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
        }

    def setup(self) -> None:
        shutil.copytree(FIXTURE, self.developer / PROJECT)
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude/CLAUDE.md").write_text("# integration test\n")
        (self.home / ".gitconfig").write_text("[user]\n\tname = lima-ai test\n\temail = test@example.com\n")
        (self.home / ".aws").mkdir(mode=0o700)
        (self.home / ".aws/config").write_text("[profile limaaitest]\nregion = eu-west-1\n")
        config = self.root / "config/lima-ai"
        config.mkdir(parents=True)
        (config / "config.toml").write_text(f'developer_dir = "{self.developer}"\nbackups_dir = "{self.backups_dir}"\n')
        (config / "oauth-token").write_text("integration-test-token\n")
        (config / "oauth-token").chmod(0o600)

    def cli(self, *args: str, confirm: bool = False, timeout: int = 1800) -> str:
        """Run lima-ai on a pty; with confirm, answer each [y/N] prompt with y as it appears.

        Answers written before a prompt is shown are lost to the pty, so this
        reads the output as it comes instead of piping answers up front. The
        [Y/n] shell offer at the end of `new` is always declined.
        """
        command = ["script", "-q", "/dev/null", sys.executable, "-m", "lima_ai", *args]
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env
        )
        output, answered = b"", 0
        deadline = time.monotonic() + timeout
        fd = proc.stdout.fileno()
        while True:
            ready, _, _ = select.select([fd], [], [], 1.0)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                output += chunk
                prompts = PROMPT.findall(output.decode(errors="replace"))
                while answered < len(prompts):
                    yes = confirm and prompts[answered] == "y/N"  # never open a shell from a test
                    proc.stdin.write(b"y\n" if yes else b"n\n")
                    proc.stdin.flush()
                    answered += 1
            if time.monotonic() > deadline:
                proc.kill()
                raise AssertionError(f"{args} timed out:\n{output.decode(errors='replace')}")
        proc.wait()
        text = output.decode(errors="replace").replace("\r\n", "\n")
        assert proc.returncode == 0, f"{args} failed:\n{text}"
        return text

    def vm(self, instance: str, script: str, workdir: str | None = None) -> str:
        argv = ["limactl", "shell"]
        if workdir:
            argv += ["--workdir", workdir]
        result = subprocess.run(
            [*argv, instance, "bash", "-c", script], env=self.env, capture_output=True, text=True, timeout=600
        )
        assert result.returncode == 0, f"{script} failed in {instance}:\n{result.stderr}"
        return result.stdout.strip()

    def compose(self, instance: str, slug: str, script: str) -> str:
        home = self.vm(instance, "printenv HOME")
        return self.vm(instance, script, workdir=f"{home}/work/{slug}")

    def cleanup(self) -> None:
        for instance in INSTANCES:
            subprocess.run(["limactl", "delete", "-f", instance], env=self.env, capture_output=True)


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    lab = Lab(tmp_path_factory.mktemp("lima-ai"))
    lab.setup()
    yield lab
    lab.cleanup()


def stale_base_reason(listing: str) -> str | None:
    """Why dev-base (as `limactl list --json dev-base` prints it) cannot serve this suite, or None."""
    mounts = json.loads(listing).get("config", {}).get("mounts", [])
    points = [mount.get("mountPoint") or mount.get("location") for mount in mounts]
    if GUEST_BACKUPS in points:
        return None
    return (
        f"dev-base has no mount at {GUEST_BACKUPS} (its mounts: {', '.join(points) or 'none'}): "
        "it was built by an older lima-ai; run `lima-ai base --rebuild` first"
    )


def served(instance: str) -> str:
    with urllib.request.urlopen(f"http://lima-{instance}.local:8002/", timeout=10) as response:
        return response.read().decode().strip()


def test_base_is_built_verified_and_sealed(lab):
    listed = subprocess.run(["limactl", "list", "--json"], env=lab.env, capture_output=True, text=True)
    names = [json.loads(line)["name"] for line in listed.stdout.splitlines() if line.strip()]
    if "dev-base" not in names:
        lab.cli("base")
    listed = subprocess.run(["limactl", "list", "--json", "dev-base"], env=lab.env, capture_output=True, text=True)
    assert json.loads(listed.stdout)["status"] == "Stopped"
    assert stale_base_reason(listed.stdout) is None, stale_base_reason(listed.stdout)


def test_two_clones_serve_their_own_content_on_the_same_port(lab):
    for workspace in ("a", "b"):
        instance = f"dev-{PROJECT}-{workspace}"
        # The fixture has no git, so --no-branch changes nothing in the VM; it exercises the flag's path.
        # --aws answers the [Y/n] question that cli() would otherwise decline.
        output = lab.cli("new", PROJECT, workspace, "--no-branch", "--aws")
        assert f"Open it with: lima-ai shell {PROJECT} {workspace}" in output
        # new leaves the connection card to the shell's greeting, so read it where the shell does.
        card = lab.vm(instance, '"$HOME/.local/bin/lima-ai-info"')
        assert "LIMA-AI - Instance Details" in card
        assert f"| Project:    {PROJECT}" in card
        assert f"| Workspace:  {workspace}" in card
        assert f"| FQDN:       lima-{instance}.local" in card
        assert "| Git branch: no git repository" in card
        assert f"`lima-ai port-forward {PROJECT} {workspace} 3000`" in card
        lab.compose(
            instance,
            PROJECT,
            f"BUILD_ID={lab.build_id} docker compose up -d --build && "
            f"docker compose exec -T web sh -c 'echo clone-{workspace} > /data/index.html'",
        )
    ip_a = socket.gethostbyname(f"lima-dev-{PROJECT}-a.local")
    ip_b = socket.gethostbyname(f"lima-dev-{PROJECT}-b.local")
    assert ip_a != ip_b
    assert served(f"dev-{PROJECT}-a") == "clone-a"
    assert served(f"dev-{PROJECT}-b") == "clone-b"
    listing = lab.cli("list")
    assert f"lima-dev-{PROJECT}-a.local" in listing


def test_clone_has_the_full_toolchain(lab):
    from lima_ai.render import guest_script

    lab.vm(f"dev-{PROJECT}-a", guest_script("verify-base.sh"))


def test_clone_has_aws_tools_and_the_hosts_aws_config(lab):
    instance = f"dev-{PROJECT}-a"
    assert lab.vm(instance, "aws --version").startswith("aws-cli/2.39.6 ")
    assert lab.vm(instance, "session-manager-plugin --version") == "1.2.896.0"
    assert lab.vm(instance, "stat -c '%a' ~/.aws ~/.aws/config") == "700\n600"
    assert lab.vm(instance, "cat ~/.aws/config") == "[profile limaaitest]\nregion = eu-west-1"


def test_port_forward_serves_the_vm_on_localhost_until_interrupted(lab):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "lima_ai", "port-forward", PROJECT, "a", f"{port}:8002"],
        env=lab.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )  # fmt: skip
    try:
        body, deadline = None, time.monotonic() + 30
        # Stop waiting as soon as lima-ai has given up: what it printed explains the failure.
        while body is None and proc.poll() is None and time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://localhost:{port}/", timeout=2) as response:
                    body = response.read().decode().strip()
            except OSError:
                time.sleep(0.5)
        if body != "clone-a":
            proc.terminate()
            output, _ = proc.communicate(timeout=20)
            pytest.fail(f"localhost:{port} answered {body!r}; lima-ai port-forward printed:\n{output}")
        proc.send_signal(signal.SIGINT)
        output, _ = proc.communicate(timeout=20)
    finally:
        # SIGTERM first: lima-ai then ends ssh. SIGKILL cannot be caught and would leave the tunnel running.
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    assert proc.returncode == 0, output
    assert "Stopped forwarding." in output
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)


def test_rm_deletes_the_vm(lab):
    lab.cli("destroy", PROJECT, "b", "--force")
    listed = subprocess.run(["limactl", "list", "--json"], env=lab.env, capture_output=True, text=True)
    assert f"dev-{PROJECT}-b" not in listed.stdout
