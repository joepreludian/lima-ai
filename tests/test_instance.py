import contextlib
import dataclasses
import json
import re
import signal
import tempfile
from pathlib import Path

import click
import pytest

from lima_ai import instance, menu, wizard
from lima_ai.config import SyncConfig, config_dir, load_config, state_dir
from lima_ai.errors import LimaAiError
from lima_ai.forward import PortForward, ssh_argv
from tests.conftest import GUEST_HOME
from tests.fakes import lima_list

INSTANCE = "dev-myapp-feat-a"
WORKDIR = f"{GUEST_HOME}/work/myapp"
CREATED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def base_then_clone(env, clone_status="Running"):
    """limactl list: only dev-base on the first call, dev-base + the clone afterwards."""
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, clone_status)))
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped")), times=1)


def existing(env, status="Running"):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, status)))


def index_of(commands, prefix):
    return next(i for i, c in enumerate(commands) if c.startswith(prefix))


OPENSSH_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----\n"


def with_ssh_keys(env, *names):
    ssh = env.home / ".ssh"
    ssh.mkdir()
    (ssh / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n")
    (ssh / "config").write_text("Host github.com\n")
    for name in names:
        (ssh / name).write_text(OPENSSH_KEY)


def keep_git_staging(env, monkeypatch):
    """Make the git staging dir outlive the push so tests can look inside it."""
    staging = env.tmp_path / "git-staging"
    real = tempfile.TemporaryDirectory

    @contextlib.contextmanager
    def fake_tempdir(prefix):
        if not prefix.startswith("lima-ai-git-"):
            with real(prefix=prefix) as tmp:
                yield tmp
            return
        staging.mkdir()
        yield str(staging)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", fake_tempdir)
    return staging


def staged_ssh_names(staging):
    ssh = staging / ".ssh"
    return sorted(p.name for p in ssh.iterdir()) if ssh.exists() else []


def set_ssh_keys(env, value):
    env.cfg = dataclasses.replace(env.cfg, sync=SyncConfig(ssh_keys=value))


def saved_config():
    return (config_dir() / "config.toml").read_text()


# --- new -------------------------------------------------------------------


def test_new_runs_every_step_in_order(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat_a", "--branch", "feat/a"])
    assert result.exit_code == 0, result.output
    cmds = env.runner.commands
    order = [
        index_of(cmds, f"limactl clone --tty=false dev-base {INSTANCE}"),
        index_of(cmds, f"limactl start --tty=false {INSTANCE}"),
        index_of(cmds, f"limactl shell {INSTANCE} bash -c 'umask 077"),
        index_of(cmds, "rsync -a --copy-unsafe-links"),
        index_of(cmds, f"rsync -a -e 'ssh -F /Users/jon/.lima/{INSTANCE}/ssh.config' /"),
        index_of(cmds, f"limactl shell {INSTANCE} mkdir -p {WORKDIR}"),
        index_of(cmds, "rsync -a --stats --exclude-from="),
        index_of(cmds, f"limactl shell {INSTANCE} git -C {WORKDIR} switch -c feat/a"),
    ]
    assert order == sorted(order)


def test_new_sends_token_over_stdin_only(env):
    env.write_token("sk-ant-oat01-secret")
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a"])
    assert not any("sk-ant-oat01-secret" in c for c in env.runner.commands)
    token_calls = [c for c in env.runner.calls if c.input and "CLAUDE_CODE_OAUTH_TOKEN" in c.input]
    assert len(token_calls) == 1
    assert token_calls[0].input == "export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-secret\n"
    assert "~/.config/lima-ai/env" in token_calls[0].command


def test_new_copies_project_into_guest_workdir(env):
    env.write_token()
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a"])
    project = next(c for c in env.runner.commands if "--exclude-from=" in c)
    assert project.endswith(f"{env.cfg.developer_dir}/preludian/myapp/ lima-{INSTANCE}:work/myapp/")
    exclude_file = state_dir() / "rsync-exclude.txt"
    assert "node_modules/" in exclude_file.read_text()


def test_new_passes_resource_overrides_to_clone(env):
    env.write_token()
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a", "--cpus", "2", "--memory", "4GiB", "--disk", "80GiB"])
    assert f"limactl clone --tty=false dev-base {INSTANCE} --cpus 2 --memory 4 --disk 80" in env.runner.commands


def test_new_prints_how_to_open_the_vm_and_leaves_the_card_to_the_shell(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    # The card is the shell's greeting (prompt.sh): new does not run lima-ai-info at all.
    assert not env.runner.find("exec ~/.local/bin/lima-ai-info")
    assert result.stdout == (
        "Open it with: lima-ai shell preludian/myapp feat-a\n"
        + f"Backups: /backups in the VM is {env.cfg.backups_dir} on this Mac, read-write.\n"
        + "docker-backup is installed in the VM; see https://lima-ai.readthedocs.io/docker-backups/\n"
    )
    assert "mDNS" not in result.output


def test_display_path_is_home_relative_and_quoted():
    assert instance.display_path(Path.home() / "Developer/backups") == "~/Developer/backups"
    assert instance.display_path(Path.home() / "My Dev/bk") == "~/'My Dev/bk'"
    assert instance.display_path(Path("/tmp/bk")) == "/tmp/bk"


def test_backups_notice_names_both_sides(env):
    text = instance.backups_notice(env.cfg)
    assert text.startswith(f"Backups: /backups in the VM is {env.cfg.backups_dir} on this Mac")
    assert "https://lima-ai.readthedocs.io/docker-backups/" in text


def test_hints_quote_a_project_path_with_spaces(env):
    ws = instance.Workspace(env.cfg, env.runner, env.home, "preludian/my app", "feat-a")
    assert ws.hint("shell") == "lima-ai shell 'preludian/my app' feat-a"


def test_new_takes_created_at_before_asking_anything(env, monkeypatch):
    env.write_token()
    base_then_clone(env)
    clock = ["2026-11-01T14:00:00Z"]
    monkeypatch.setattr(instance, "utc_now", lambda: clock[0])
    ask_branch = wizard.ask_branch

    def slow_answer(workspace):  # the user spends time at the prompt
        clock[0] = "2026-11-01T14:05:00Z"
        return ask_branch(workspace)

    monkeypatch.setattr(wizard, "ask_branch", slow_answer)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    record = json.loads((state_dir() / f"instances/{INSTANCE}.json").read_text())
    assert record["created_at"] == "2026-11-01T14:00:00Z"
    assert "LIMA_AI_CREATED_AT=2026-11-01T14:00:00Z\n" in instance_file_pushes(env)[0].input


def info_script_pushes(env):
    return [c for c in env.runner.calls if c.input and "hostname" in c.input and "lima-ai-info" in c.command]


def test_new_installs_the_guest_info_script(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    pushes = info_script_pushes(env)
    assert len(pushes) == 1
    assert pushes[0].argv[:3] == ["limactl", "shell", INSTANCE]
    assert "~/.local/bin/lima-ai-info" in pushes[0].command
    assert "chmod 755" in pushes[0].command


def prompt_pushes(env):
    return [c for c in env.runner.calls if c.input and "l-ai" in c.input and "prompt.sh" in c.command]


def test_new_installs_the_prompt_and_hooks_it_into_bashrc(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    pushes = prompt_pushes(env)
    assert len(pushes) == 1
    assert pushes[0].argv[:3] == ["limactl", "shell", INSTANCE]
    assert "~/.config/lima-ai/prompt.sh" in pushes[0].command
    assert "~/.bashrc" in pushes[0].command


def claude_setup_pushes(env):
    return [
        c
        for c in env.runner.calls
        if c.input and "hasCompletedOnboarding" in c.input and "rtk init -g --auto-patch" in c.input
    ]


def test_new_sets_up_claude_after_copying_its_config(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    pushes = claude_setup_pushes(env)
    assert len(pushes) == 1
    assert pushes[0].argv[:3] == ["limactl", "shell", INSTANCE]
    assert "~/.local/bin/lima-ai-claude-setup" in pushes[0].command
    assert "chmod 755" in pushes[0].command
    cmds = env.runner.commands
    assert index_of(cmds, "rsync -a --copy-unsafe-links") < cmds.index(pushes[0].command)


def test_sync_claude_sets_up_claude_too(env):
    env.write_token()
    existing(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert len(claude_setup_pushes(env)) == 1


def test_sync_claude_installs_the_prompt_too(env):
    env.write_token()
    existing(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert len(prompt_pushes(env)) == 1


def test_new_records_instance_for_list(env):
    env.write_token()
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a"])
    record = json.loads((state_dir() / f"instances/{INSTANCE}.json").read_text())
    assert record.keys() == {"project", "slug", "workspace", "created_at"}
    assert (record["project"], record["slug"], record["workspace"]) == ("preludian/myapp", "myapp", "feat-a")
    assert CREATED_AT.fullmatch(record["created_at"])


def instance_file_pushes(env):
    return [c for c in env.runner.calls if c.input and c.input.startswith("LIMA_AI_PROJECT=")]


def test_new_writes_the_instance_file_into_the_vm(env):
    env.write_token()
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a"])
    record = json.loads((state_dir() / f"instances/{INSTANCE}.json").read_text())
    pushes = instance_file_pushes(env)
    assert len(pushes) == 1
    assert pushes[0].argv[:3] == ["limactl", "shell", INSTANCE]
    assert "umask 077" in pushes[0].command
    assert "cat > ~/.config/lima-ai/instance" in pushes[0].command
    assert pushes[0].input == (
        "LIMA_AI_PROJECT=preludian/myapp\nLIMA_AI_WORKSPACE=feat-a\nLIMA_AI_WORKDIR=work/myapp\n"
        f"LIMA_AI_CREATED_AT={record['created_at']}\n"
    )


def test_sync_claude_leaves_an_existing_instance_file_alone(env):
    env.write_token()
    existing(env)
    env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert env.runner.find("test -f ~/.config/lima-ai/instance")
    assert instance_file_pushes(env) == []


def test_sync_claude_writes_a_missing_instance_file_from_the_record(env):
    env.write_token()
    existing(env)
    env.runner.on("test -f ~/.config/lima-ai/instance", returncode=1)
    (state_dir() / "instances").mkdir(parents=True)
    (state_dir() / f"instances/{INSTANCE}.json").write_text(
        json.dumps(
            {"project": "preludian/myapp", "slug": "myapp", "workspace": "feat-a", "created_at": "2026-11-01T14:03:22Z"}
        )
    )
    env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    pushes = instance_file_pushes(env)
    assert len(pushes) == 1
    assert "LIMA_AI_CREATED_AT=2026-11-01T14:03:22Z\n" in pushes[0].input


def test_sync_claude_writes_unknown_created_at_when_the_record_predates_it(env):
    env.write_token()
    existing(env)
    env.runner.on("test -f ~/.config/lima-ai/instance", returncode=1)
    env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    pushes = instance_file_pushes(env)
    assert len(pushes) == 1
    assert "LIMA_AI_CREATED_AT=unknown\n" in pushes[0].input
    assert "LIMA_AI_PROJECT=preludian/myapp\n" in pushes[0].input


def test_new_creates_backups_dir(env):
    env.write_token()
    base_then_clone(env)
    env.invoke(["new", "preludian/myapp", "feat-a"])
    assert env.cfg.backups_dir.is_dir()


def test_new_warns_when_ssh_agent_has_no_key(env):
    env.write_token()
    base_then_clone(env)
    env.runner.on("ssh-add -l", returncode=1, stdout="The agent has no identities.\n")
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0
    assert "ssh-agent" in result.output


def test_new_without_token_asks_for_auth_before_cloning(env):
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "lima-ai auth" in result.output
    assert not env.runner.find("limactl clone")


def test_new_without_base_asks_for_base(env):
    env.write_token()
    env.runner.on("limactl list --json", "")
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "lima-ai base" in result.output


def test_new_with_running_base_is_refused(env):
    env.write_token()
    env.runner.on("limactl list --json", lima_list(("dev-base", "Running")))
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "limactl stop dev-base" in result.output
    assert not env.runner.find("limactl clone")


def test_new_with_existing_instance_is_refused(env):
    env.write_token()
    existing(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "already exists" in result.output
    assert not env.runner.find("limactl clone")


def test_new_with_missing_project_is_refused(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/nope", "feat-a"])
    assert result.exit_code == 1
    assert not env.runner.find("limactl clone")


def test_new_with_bad_memory_fails_before_cloning(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a", "--memory", "lots"])
    assert result.exit_code == 1
    assert not env.runner.find("limactl clone")


def test_new_failure_after_clone_keeps_vm_and_suggests_next_steps(env):
    env.write_token()
    base_then_clone(env)
    env.runner.on("--exclude-from=", returncode=23, stderr="rsync error")
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "error [sync]" in result.output
    assert f"{INSTANCE} is kept" in result.output
    assert "lima-ai sync preludian/myapp feat-a" in result.output
    assert "lima-ai destroy preludian/myapp feat-a" in result.output
    assert not env.runner.find("limactl delete")


# --- sync / sync-claude / shell / start / stop ------------------------------------


def test_sync_on_clean_guest_runs_without_asking(env):
    existing(env)
    result = env.invoke(["sync", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("--exclude-from=")
    assert "overwrit" in result.output


def test_sync_on_dirty_guest_asks_and_aborts_on_no(env):
    existing(env)
    env.runner.on("status --porcelain", " M app.py\n")
    result = env.invoke(["sync", "preludian/myapp", "feat-a"], input="n\n")
    assert result.exit_code == 1
    assert "app.py" in result.output
    assert not env.runner.find("--exclude-from=")


def test_sync_on_dirty_guest_proceeds_on_yes(env):
    existing(env)
    env.runner.on("status --porcelain", " M app.py\n")
    result = env.invoke(["sync", "preludian/myapp", "feat-a"], input="y\n")
    assert result.exit_code == 0
    assert env.runner.find("--exclude-from=")


def test_sync_needs_running_vm(env):
    existing(env, status="Stopped")
    result = env.invoke(["sync", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "lima-ai start preludian/myapp feat-a" in result.output


SSH_CONFIG = Path(f"/Users/jon/.lima/{INSTANCE}/ssh.config")  # what tests.fakes.lima_list reports


@pytest.fixture
def free_ports(monkeypatch):
    """Tests must not depend on which ports this machine has open."""
    monkeypatch.setattr(instance, "port_in_use", lambda port: False)


def test_port_forward_holds_one_ssh_tunnel_until_ctrl_c(env, free_ports):
    existing(env)
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000", "8080:5173"])
    assert result.exit_code == 0, result.output
    call = env.runner.find("ssh -F")[0]
    assert call.argv == ssh_argv(SSH_CONFIG, INSTANCE, [PortForward(3000, 3000), PortForward(8080, 5173)])
    assert call.interactive
    assert f"Forwarding {INSTANCE} to this Mac. Press Ctrl-C to stop." in result.output
    assert "  http://localhost:3000  ->  port 3000 in the VM" in result.output
    assert "  http://localhost:8080  ->  port 5173 in the VM" in result.output
    # A terminal echoes ^C and stays on that line, so the stop note brings its own newline.
    assert result.output.endswith("port 5173 in the VM\n\nStopped forwarding.\n")
    assert "Aborted" not in result.output


@pytest.mark.parametrize("status", [0, 255])
def test_port_forward_reports_a_tunnel_that_closes_on_its_own(env, free_ports, status):
    existing(env)
    env.runner.on("ssh -F", returncode=status)
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 1
    assert f"error [port-forward]: the tunnel to {INSTANCE} closed" in result.output
    assert "Stopped forwarding." not in result.output


def test_port_forward_refuses_a_taken_mac_port_before_starting(env, monkeypatch):
    existing(env)
    monkeypatch.setattr(instance, "port_in_use", lambda port: port == 8080)
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000", "8080:5173"])
    assert result.exit_code == 1
    assert "error [port-forward]: port 8080 is already in use on this Mac" in result.output
    assert "lsof -nP -iTCP:8080 -sTCP:LISTEN" in result.output
    assert "Forwarding" not in result.output
    assert not env.runner.find("ssh -F")


def test_port_forward_needs_running_vm(env, free_ports):
    existing(env, status="Stopped")
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 1
    assert "lima-ai start preludian/myapp feat-a" in result.output
    assert not env.runner.find("ssh -F")


def test_port_forward_needs_a_vm_that_exists(env, free_ports):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped")))
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 1
    assert f"no VM named {INSTANCE}; create it with `lima-ai new preludian/myapp feat-a`" in result.output
    assert not env.runner.find("ssh -F")


def test_port_forward_needs_ssh_and_says_so_before_running_anything(env, free_ports, monkeypatch):
    without_ssh = env.tmp_path / "bin-without-ssh"
    without_ssh.mkdir()
    (without_ssh / "limactl").write_text("#!/bin/sh\nexit 99\n")
    (without_ssh / "limactl").chmod(0o755)
    monkeypatch.setenv("PATH", str(without_ssh))
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 1
    assert "error [preflight]: ssh not found on PATH (ssh ships with macOS; check your PATH)" in result.output
    assert not env.runner.calls


def test_port_forward_with_only_ports_forwards_the_vm_picked_in_the_menu(env, free_ports, monkeypatch):
    two_running(env)
    monkeypatch.setattr(menu, "choose_vm", lambda rows: ("other/thing", "b"))
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "3000"], interactive=True)
    assert result.exit_code == 0, result.output
    assert tunnel(env) == (["3000:localhost:3000"], f"lima-{OTHER}")
    assert "Ports" not in result.output  # the ports were given: nothing to ask


def test_port_forward_outside_a_terminal_uses_the_only_running_vm_and_says_which(env, free_ports):
    existing(env)
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "3000"], interactive=False)
    assert result.exit_code == 0, result.output
    assert "port-forward: preludian/myapp feat-a" in result.output
    assert env.runner.find("ssh -F")[0].argv[-1] == f"lima-{INSTANCE}"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "PORT is required outside a terminal"),
        (["preludian/myapp", "feat-a"], "PORT is required outside a terminal"),
        (["preludian/myapp"], "both PROJECT and WORKSPACE"),
        (["preludian/myapp", "feat-a", "web"], "'web' is not a port"),
        (["3000", "3000"], "Mac port 3000 is given twice"),
    ],
)
def test_port_forward_usage_errors_run_nothing(env, args, message):
    result = env.invoke(["port-forward", *args], interactive=False)
    assert result.exit_code == 2
    assert message in result.output
    assert not env.runner.calls


def test_port_forward_outside_a_terminal_with_several_vms_running_shows_a_command_that_has_a_port(env, free_ports):
    two_running(env)
    result = env.invoke(["port-forward", "3000"], interactive=False)
    assert result.exit_code == 1
    assert "several workspace VMs are running:" in result.output
    assert "name one: lima-ai port-forward PROJECT WORKSPACE PORT..." in result.output
    assert not env.runner.find("ssh -F")


def test_port_forward_takes_over_sigterm_while_the_tunnel_runs(env, free_ports, monkeypatch):
    """A `kill` of lima-ai must end ssh too, so the command has to hold the tunnel under ending_on_signals."""
    existing(env)
    before = signal.getsignal(signal.SIGTERM)
    during = []
    fake_run = env.runner.run

    def run(argv, **kwargs):
        if argv[0] == "ssh":
            during.append(signal.getsignal(signal.SIGTERM))
        return fake_run(argv, **kwargs)

    monkeypatch.setattr(env.runner, "run", run)
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 0, result.output
    assert during and during[0] is not before
    with pytest.raises(SystemExit) as stop:
        during[0](signal.SIGTERM, None)
    assert stop.value.code == 143
    assert signal.getsignal(signal.SIGTERM) is before


def test_port_forward_says_the_workspace_is_missing_when_it_reads_a_port_as_one(env, free_ports):
    """`port-forward PROJECT 3000 8000`: 3000 lands in the workspace slot. Do not suggest creating a VM named 3000."""
    existing(env)
    result = env.invoke(["port-forward", "preludian/myapp", "3000", "8000"])
    assert result.exit_code == 2
    assert "If 3000 is a port, the workspace is missing" in result.output
    assert "lima-ai port-forward PROJECT WORKSPACE PORT..." in result.output
    assert "lima-ai new" not in result.output
    assert not env.runner.find("ssh -F")


def test_port_forward_accepts_a_numeric_workspace_that_exists(env, free_ports):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), ("dev-myapp-1234", "Running")))
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "preludian/myapp", "1234", "3000"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("ssh -F")[0].argv[-1] == "lima-dev-myapp-1234"


def tunnel(env):
    """(the -L values, the ssh host) of the one tunnel that was started."""
    [call] = env.runner.find("ssh -F")
    return [call.argv[i + 1] for i, arg in enumerate(call.argv) if arg == "-L"], call.argv[-1]


def test_forward_is_still_accepted_as_the_old_name(env, free_ports):
    """VMs made before the rename print `lima-ai forward ...` in their tips until their next sync-claude."""
    existing(env)
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["forward", "preludian/myapp", "feat-a", "3000"])
    assert result.exit_code == 0, result.output
    assert tunnel(env) == (["3000:localhost:3000"], f"lima-{INSTANCE}")


def test_help_lists_port_forward_and_not_the_old_name(env):
    commands = [line.split()[0] for line in env.invoke(["--help"]).output.split("Commands:\n")[1].splitlines()]
    assert "port-forward" in commands
    assert "forward" not in commands


def test_port_forward_alone_asks_for_the_vm_then_the_ports_and_enter_takes_3000(env, free_ports, monkeypatch):
    two_running(env)
    seen = pick_from_menu(monkeypatch, ("other/thing", "b"))
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward"], input="\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert len(seen) == 1
    assert tunnel(env) == (["3000:localhost:3000"], f"lima-{OTHER}")


def test_port_forward_explains_the_port_notation_for_the_vm_before_asking(env, free_ports, monkeypatch):
    two_running(env)
    pick_from_menu(monkeypatch, ("other/thing", "b"))
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    output = env.invoke(["port-forward"], input="\n", interactive=True).output
    question = output.index("Ports [3000]:")
    assert -1 < output.find(OTHER) < question
    assert -1 < output.find("8080:3000") < question


def test_port_forward_with_names_and_no_port_asks_for_the_ports(env, free_ports):
    existing(env)
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a"], input="8080:3000 9000\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert tunnel(env) == (["8080:localhost:3000", "9000:localhost:9000"], f"lima-{INSTANCE}")


@pytest.mark.parametrize(
    ("answer", "complaint"),
    [
        ("web", "'web' is not a port"),
        ("70000", "port 70000 is out of range"),
        ("3000 3000", "Mac port 3000 is given twice"),
        (" ", ""),
    ],
)
def test_port_forward_asks_again_after_an_answer_that_is_not_ports(env, free_ports, answer, complaint):
    existing(env)
    env.runner.on("ssh -F", raises=KeyboardInterrupt())
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a"], input=f"{answer}\n5173\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert complaint in result.output
    assert result.output.count("Ports [3000]:") == 2
    assert tunnel(env) == (["5173:localhost:5173"], f"lima-{INSTANCE}")


def test_port_forward_says_a_named_vm_is_stopped_before_asking_for_ports(env, free_ports):
    existing(env, status="Stopped")
    result = env.invoke(["port-forward", "preludian/myapp", "feat-a"], input="\n", interactive=True)
    assert result.exit_code == 1
    assert "lima-ai start preludian/myapp feat-a" in result.output
    assert "Ports" not in result.output


def test_port_forward_does_not_ask_for_ports_when_the_workspace_slot_holds_one(env, free_ports):
    existing(env)
    result = env.invoke(["port-forward", "preludian/myapp", "3000"], input="\n", interactive=True)
    assert result.exit_code == 2
    assert "If 3000 is a port, the workspace is missing" in result.output
    assert "Ports" not in result.output
    assert not env.runner.find("ssh -F")


def test_sync_claude_pushes_token_claude_and_git(env):
    env.write_token()
    existing(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert [c for c in env.runner.calls if c.input and "CLAUDE_CODE_OAUTH_TOKEN" in c.input]
    assert env.runner.find("--copy-unsafe-links")
    assert not env.runner.find("--exclude-from=")
    assert len(info_script_pushes(env)) == 1


# --- SSH private keys ---------------------------------------------------------------


def test_sync_claude_asks_before_copying_keys_and_remembers_yes(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env, "id_ed25519", "work.key")
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "id_ed25519, work.key" in result.output
    assert staged_ssh_names(staging) == ["id_ed25519", "known_hosts", "work.key"]
    assert saved_config() == "[sync]\nssh_keys = true\n"
    assert str(config_dir() / "config.toml") in result.output


def test_sync_claude_remembers_no_and_keeps_keys_out(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env, "id_ed25519")
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"], input="n\n")
    assert result.exit_code == 0, result.output
    assert staged_ssh_names(staging) == ["known_hosts"]
    assert saved_config() == "[sync]\nssh_keys = false\n"


def test_sync_claude_default_answer_is_no(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env, "id_ed25519")
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"], input="\n")
    assert result.exit_code == 0, result.output
    assert staged_ssh_names(staging) == ["known_hosts"]
    assert saved_config() == "[sync]\nssh_keys = false\n"


def test_sync_claude_follows_a_saved_yes_without_asking(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env, "id_ed25519")
    set_ssh_keys(env, True)
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output
    assert staged_ssh_names(staging) == ["id_ed25519", "known_hosts"]
    assert not (config_dir() / "config.toml").exists()


def test_sync_claude_follows_a_saved_no_without_asking(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env, "id_ed25519")
    set_ssh_keys(env, False)
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output
    assert staged_ssh_names(staging) == ["known_hosts"]


def test_sync_claude_does_not_ask_when_there_are_no_keys(env, monkeypatch):
    env.write_token()
    existing(env)
    with_ssh_keys(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert "[y/N]" not in result.output
    assert not (config_dir() / "config.toml").exists()


def test_new_asks_about_keys_before_cloning(env, monkeypatch):
    env.write_token()
    base_then_clone(env)
    with_ssh_keys(env, "id_ed25519")
    staging = keep_git_staging(env, monkeypatch)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="y\n")
    assert result.exit_code == 0, result.output
    assert result.output.index("[y/N]") < result.output.index("Cloning dev-base")
    assert staged_ssh_names(staging) == ["id_ed25519", "known_hosts"]
    assert saved_config() == "[sync]\nssh_keys = true\n"


def test_shell_opens_interactive_shell_in_workdir(env):
    existing(env)
    result = env.invoke(["shell", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0
    call = env.runner.find(f"limactl shell --workdir {WORKDIR} {INSTANCE}")[0]
    assert call.argv[-1] == INSTANCE
    assert call.interactive


OTHER = "dev-thing-b"


def write_record(name: str, project: str, slug: str, workspace: str) -> None:
    folder = state_dir() / "instances"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({"project": project, "slug": slug, "workspace": workspace}))


def two_running(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Running"), (OTHER, "Running")))
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    write_record(OTHER, "other/thing", "thing", "b")


def test_shell_without_arguments_opens_the_only_running_vm(env):
    three_vms(env)  # dev-base stopped, INSTANCE running, OTHER stopped, `default` running
    result = env.invoke(["shell"])
    assert result.exit_code == 0, result.output
    assert env.runner.find(f"limactl shell --workdir {WORKDIR} {INSTANCE}")[0].interactive


def test_shell_without_arguments_ignores_vms_that_are_not_workspaces(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Running"), ("default", "Running")))
    result = env.invoke(["shell"])
    assert result.exit_code == 1
    assert "no running workspace VMs" in result.output


def test_shell_without_arguments_errors_and_lists_stopped_vms_when_none_runs(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Stopped"), (OTHER, "Stopped")))
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    write_record(OTHER, "other/thing", "thing", "b")
    result = env.invoke(["shell"])
    assert result.exit_code == 1
    assert "error [shell]: no running workspace VMs; start one with `lima-ai start PROJECT WORKSPACE`" in result.output
    assert "preludian/myapp  feat-a  Stopped" in result.output
    assert "other/thing      b       Stopped" in result.output
    assert not env.runner.find("limactl shell")


def test_shell_without_arguments_skips_vms_without_a_record(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Running"), (OTHER, "Running")))
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    result = env.invoke(["shell"])
    assert result.exit_code == 0, result.output
    assert env.runner.find(f"limactl shell --workdir {WORKDIR} {INSTANCE}")
    assert not env.runner.find(f"limactl shell --workdir {GUEST_HOME}/work/thing")


def test_shell_without_arguments_prints_the_list_when_stdin_is_not_a_terminal(env):
    two_running(env)
    result = env.invoke(["shell"], interactive=False)
    assert result.exit_code == 1
    assert "several workspace VMs are running:" in result.output
    assert result.output.splitlines()[1].split() == ["PROJECT", "WORKSPACE", "STATUS", "BRANCH", "FOLDER", "FQDN"]
    rows = [line.split() for line in result.output.splitlines()[2:4]]  # the branch in between is two words here
    assert [(row[0], row[1], row[-2]) for row in rows] == [("myapp", "feat-a", "preludian"), ("thing", "b", "other")]
    assert "open one with: lima-ai shell PROJECT WORKSPACE" in result.output
    assert not env.runner.find("limactl shell --workdir")


def test_shell_without_arguments_opens_the_vm_picked_in_the_menu(env, monkeypatch):
    two_running(env)
    seen = []
    monkeypatch.setattr(menu, "choose_vm", lambda rows: seen.append(rows) or ("other/thing", "b"))
    result = env.invoke(["shell"], interactive=True)
    assert result.exit_code == 0, result.output
    assert [(r.project, r.workspace, r.status) for r in seen[0]] == [
        ("preludian/myapp", "feat-a", "Running"),
        ("other/thing", "b", "Running"),
    ]
    assert env.runner.find(f"limactl shell --workdir {GUEST_HOME}/work/thing {OTHER}")[0].interactive


def test_shell_without_arguments_aborts_when_the_menu_is_cancelled(env, monkeypatch):
    two_running(env)
    monkeypatch.setattr(menu, "choose_vm", lambda rows: None)
    result = env.invoke(["shell"], interactive=True)
    assert result.exit_code == 1
    assert not env.runner.find("limactl shell --workdir")


def test_shell_with_one_argument_is_a_usage_error(env):
    result = env.invoke(["shell", "preludian/myapp"])
    assert result.exit_code == 2
    assert "both PROJECT and WORKSPACE" in result.output


def test_start_and_stop(env):
    existing(env, status="Stopped")
    assert env.invoke(["start", "preludian/myapp", "feat-a"]).exit_code == 0
    assert f"limactl start --tty=false {INSTANCE}" in env.runner.commands
    assert env.invoke(["stop", "preludian/myapp", "feat-a"]).exit_code == 0
    assert f"limactl stop {INSTANCE}" in env.runner.commands


def test_commands_on_unknown_vm_say_so(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped")))
    result = env.invoke(["stop", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert f"no VM named {INSTANCE}" in result.output


def test_commands_work_after_host_project_folder_is_gone(env):
    existing(env, status="Stopped")
    result = env.invoke(["start", "preludian/deleted", "feat-a"])
    assert result.exit_code == 1
    assert "no VM named dev-deleted-feat-a" in result.output


# --- list ---------------------------------------------------------------------------


def three_vms(env):
    env.runner.on(
        "limactl list --json",
        lima_list(
            ("dev-base", "Stopped"), (INSTANCE, "Running"), ("dev-other-thing-b", "Stopped"), ("default", "Running")
        ),
    )
    env.runner.on(f"limactl shell {INSTANCE} git -C {WORKDIR} rev-parse HEAD", "0123456789abcdef\n")
    env.runner.on(f"limactl shell {INSTANCE} git -C {WORKDIR} symbolic-ref -q --short HEAD", "feat-a-work\n")
    (state_dir() / "instances").mkdir(parents=True)
    (state_dir() / f"instances/{INSTANCE}.json").write_text(
        json.dumps({"project": "preludian/myapp", "slug": "myapp", "workspace": "feat-a"})
    )


def test_list_shows_the_project_by_its_last_folder_and_the_folders_above_it_in_their_own_column(env):
    three_vms(env)
    result = env.invoke(["list"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == ["PROJECT", "WORKSPACE", "STATUS", "BRANCH", "FOLDER", "FQDN"]
    assert lines[1].split() == ["myapp", "feat-a", "Running", "feat-a-work", "preludian", f"lima-{INSTANCE}.local"]
    assert lines[2].split() == ["?", "other-thing-b", "Stopped", "-", "-", "lima-dev-other-thing-b.local"]
    assert len(lines) == 3


@pytest.mark.parametrize(
    ("project", "name", "folder"),
    [("myapp", "myapp", "-"), ("clients/acme/myapp", "myapp", "clients/acme")],
)
def test_list_folder_is_everything_above_the_project(env, project, name, folder):
    three_vms(env)
    write_record(INSTANCE, project, "myapp", "feat-a")
    row = env.invoke(["list"]).output.splitlines()[1].split()
    assert (row[0], row[4]) == (name, folder)


BOLD, DIM, RESET = "\x1b[1m", "\x1b[2m", "\x1b[0m"


def test_list_in_a_terminal_bolds_project_and_workspace_and_dims_a_vm_that_is_not_running(env):
    three_vms(env)
    plain = env.invoke(["list"]).output
    styled = env.invoke(["list"], color=True).output
    assert "\x1b" not in plain  # a pipe gets text only
    assert click.unstyle(styled) == plain  # the columns stay aligned under the styling
    header, running, stopped = styled.splitlines()
    assert "\x1b" not in header
    assert running.startswith(f"{BOLD}myapp{RESET}")
    assert f"{BOLD}feat-a{RESET}" in running
    assert running.count(BOLD) == 2 and DIM not in running
    assert stopped.startswith(DIM) and stopped.endswith(RESET) and BOLD not in stopped


def test_list_reads_records_written_before_the_workspace_rename(env):
    three_vms(env)
    (state_dir() / f"instances/{INSTANCE}.json").write_text(
        json.dumps({"project": "preludian/myapp", "slug": "myapp", "feat": "feat-a"})
    )
    result = env.invoke(["list"])
    assert result.output.splitlines()[1].split()[:2] == ["myapp", "feat-a"]


def test_list_does_not_shell_into_stopped_vms(env):
    three_vms(env)
    env.invoke(["list"])
    assert not env.runner.find("limactl shell dev-other-thing-b")


def test_list_shows_no_branch_when_the_workdir_is_not_a_repository(env):
    three_vms(env)
    env.runner.on(f"limactl shell {INSTANCE} git -C {WORKDIR} rev-parse HEAD", "", returncode=128)
    result = env.invoke(["list"])
    assert result.output.splitlines()[1].split()[3] == "-"


def test_ls_is_an_alias_for_list(env):
    three_vms(env)
    assert env.invoke(["ls"]).output == env.invoke(["list"]).output


def test_list_with_no_vms(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped")))
    result = env.invoke(["list"])
    assert result.exit_code == 0
    assert "no workspace VMs" in result.output
    assert "lima-ai new" in result.output


# --- rm ---------------------------------------------------------------------------


def test_rm_clean_running_vm_with_yes_deletes_without_asking(env):
    existing(env)
    env.runner.on("@{u}..", "")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"])
    assert result.exit_code == 0, result.output
    assert f"limactl delete -f {INSTANCE}" in env.runner.commands


def test_rm_asks_once_without_yes(env):
    existing(env)
    result = env.invoke(["destroy", "preludian/myapp", "feat-a"], input="n\n")
    assert result.exit_code == 1
    assert not env.runner.find("limactl delete")


def test_rm_dirty_vm_asks_second_confirmation_even_with_yes(env):
    existing(env)
    env.runner.on("status --porcelain", "?? notes.txt\n")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"], input="n\n")
    assert result.exit_code == 1
    assert "notes.txt" in result.output
    assert not env.runner.find("limactl delete")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"], input="y\n")
    assert result.exit_code == 0
    assert env.runner.find("limactl delete")


def test_rm_unpushed_commits_without_upstream_checks_all_local_commits(env):
    existing(env)
    env.runner.on("@{u}..", returncode=128, stderr="fatal: no upstream configured")
    env.runner.on("log --oneline HEAD --not --remotes", "abc123 wip: login form\n")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"], input="n\n")
    assert result.exit_code == 1
    assert "abc123 wip: login form" in result.output
    assert not env.runner.find("limactl delete")


def test_rm_force_skips_both_confirmations(env):
    existing(env)
    env.runner.on("status --porcelain", " M app.py\n")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--force"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("limactl delete")


def test_rm_stopped_vm_cannot_check_work_and_asks_once(env):
    existing(env, status="Stopped")
    result = env.invoke(["destroy", "preludian/myapp", "feat-a"], input="y\n")
    assert result.exit_code == 0
    assert "stopped" in result.output
    assert not env.runner.find("status --porcelain")
    assert env.runner.find("limactl delete")


def test_rm_missing_workdir_is_not_unsaved_work(env):
    existing(env)
    env.runner.on(f"test -d {WORKDIR}", returncode=1)
    result = env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("limactl delete")


def test_rm_forgets_instance_record(env):
    existing(env)
    (state_dir() / "instances").mkdir(parents=True)
    record = state_dir() / f"instances/{INSTANCE}.json"
    record.write_text("{}")
    env.invoke(["destroy", "preludian/myapp", "feat-a", "--yes"])
    assert not record.exists()


def two_workspaces(env, other_status="Stopped"):
    env.runner.on(
        "limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Running"), (OTHER, other_status))
    )
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    write_record(OTHER, "other/thing", "thing", "b")
    env.runner.on("@{u}..", "")
    return [
        instance.Workspace(env.cfg, env.runner, env.home, "preludian/myapp", "feat-a"),
        instance.Workspace(env.cfg, env.runner, env.home, "other/thing", "b"),
    ]


def test_remove_many_reports_each_vm_and_checks_only_running_ones(env):
    workspaces = two_workspaces(env)
    env.runner.on("status --porcelain", " M app.py\n")
    lines, unsaved = instance.removal_report(workspaces)
    assert lines == [
        f"  {INSTANCE} (preludian/myapp feat-a)",
        "    Uncommitted changes:",
        "     M app.py",
        f"  {OTHER} (other/thing b)",
        "    stopped, so unsaved work in it cannot be checked",
    ]
    assert unsaved is True
    assert all(OTHER not in call.command for call in env.runner.find("status --porcelain"))


def test_remove_many_asks_once_then_deletes_in_order(env, monkeypatch):
    workspaces = two_workspaces(env)
    asked = []
    monkeypatch.setattr(instance.click, "confirm", lambda msg, **kw: asked.append(msg))
    instance.remove_many(workspaces, yes=False, force=False)
    assert asked == ["Delete 2 VMs?"]
    assert [c for c in env.runner.commands if "limactl delete" in c] == [
        f"limactl delete -f {INSTANCE}",
        f"limactl delete -f {OTHER}",
    ]
    assert not (state_dir() / f"instances/{INSTANCE}.json").exists()
    assert not (state_dir() / f"instances/{OTHER}.json").exists()


def test_remove_many_warns_in_the_question_when_work_is_unsaved(env, monkeypatch):
    workspaces = two_workspaces(env)
    env.runner.on("status --porcelain", "?? notes.txt\n")
    asked = []
    monkeypatch.setattr(instance.click, "confirm", lambda msg, **kw: asked.append(msg))
    instance.remove_many(workspaces[:1], yes=True, force=False)
    assert asked == ["This work exists only in the VMs and will be lost. Delete 1 VM?"]


def test_remove_many_with_yes_skips_the_question_when_nothing_is_unsaved(env, monkeypatch):
    workspaces = two_workspaces(env)
    monkeypatch.setattr(instance.click, "confirm", lambda *a, **kw: pytest.fail("asked"))
    instance.remove_many(workspaces, yes=True, force=False)
    assert len(env.runner.find("limactl delete")) == 2


def test_remove_many_with_force_never_asks(env, monkeypatch):
    workspaces = two_workspaces(env)
    env.runner.on("status --porcelain", "?? notes.txt\n")
    monkeypatch.setattr(instance.click, "confirm", lambda *a, **kw: pytest.fail("asked"))
    instance.remove_many(workspaces, yes=False, force=True)
    assert len(env.runner.find("limactl delete")) == 2


def test_remove_many_stops_at_the_first_failed_delete(env):
    workspaces = two_workspaces(env)
    env.runner.on(f"limactl delete -f {INSTANCE}", returncode=1, stderr="boom")
    with pytest.raises(LimaAiError):
        instance.remove_many(workspaces, yes=False, force=True)
    assert not env.runner.find(f"limactl delete -f {OTHER}")
    assert (state_dir() / f"instances/{OTHER}.json").exists()


def test_remove_many_reports_an_unreachable_running_vm_and_still_deletes_it_with_force(env):
    workspaces = two_workspaces(env, other_status="Running")
    env.runner.on(f"limactl shell {OTHER} printenv HOME", returncode=255, stderr="ssh: connect to host port 22")
    lines, unsaved = instance.removal_report(workspaces)
    assert lines[-2:] == [
        f"  {OTHER} (other/thing b)",
        f"    could not be checked for unsaved work: `limactl shell {OTHER} printenv HOME` failed (exit 255)",
    ]
    assert unsaved is True
    instance.remove_many(workspaces, yes=False, force=True)
    assert len(env.runner.find("limactl delete")) == 2


def test_destroy_without_arguments_with_no_vms_says_so(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped")))
    result = env.invoke(["destroy"], interactive=True)
    assert result.exit_code == 0, result.output
    assert "no workspace VMs; nothing to destroy" in result.output
    assert not env.runner.find("limactl delete")


def test_destroy_without_arguments_needs_a_terminal(env):
    two_workspaces(env)
    result = env.invoke(["destroy"], interactive=False)
    assert result.exit_code == 1
    assert "error [destroy]: destroy needs PROJECT WORKSPACE when stdin is not a terminal" in result.output
    assert result.output.splitlines()[1].split() == ["PROJECT", "WORKSPACE", "STATUS", "BRANCH", "FOLDER", "FQDN"]
    assert not env.runner.find("limactl delete")


def test_destroy_without_arguments_offers_only_recorded_workspace_vms(env, monkeypatch):
    three_vms(env)  # dev-base stopped, INSTANCE running, dev-other-thing-b stopped (no record), default running
    seen = []
    monkeypatch.setattr(menu, "choose_vms", lambda rows: seen.append(rows) or None)
    env.invoke(["destroy"], interactive=True)
    assert [(r.project, r.workspace, r.status) for r in seen[0]] == [("preludian/myapp", "feat-a", "Running")]


def test_destroy_without_arguments_aborts_when_the_checklist_is_cancelled(env, monkeypatch):
    two_workspaces(env)
    monkeypatch.setattr(menu, "choose_vms", lambda rows: None)
    result = env.invoke(["destroy"], interactive=True)
    assert result.exit_code == 1
    assert "Aborted" in result.output
    assert not env.runner.find("limactl delete")


def test_destroy_without_arguments_with_nothing_ticked_deletes_nothing(env, monkeypatch):
    two_workspaces(env)
    monkeypatch.setattr(menu, "choose_vms", lambda rows: [])
    result = env.invoke(["destroy"], interactive=True)
    assert result.exit_code == 0, result.output
    assert "Nothing selected." in result.output
    assert not env.runner.find("limactl delete")
    assert not env.runner.find("status --porcelain")


def test_destroy_without_arguments_asks_once_and_deletes_the_ticked_vms(env, monkeypatch):
    two_workspaces(env)
    monkeypatch.setattr(menu, "choose_vms", lambda rows: [("preludian/myapp", "feat-a"), ("other/thing", "b")])
    result = env.invoke(["destroy"], interactive=True, input="n\n")
    assert result.exit_code == 1
    assert "Will delete:" in result.output
    assert result.output.count("Delete 2 VMs?") == 1
    assert not env.runner.find("limactl delete")
    result = env.invoke(["destroy"], interactive=True, input="y\n")
    assert result.exit_code == 0, result.output
    assert [c for c in env.runner.commands if "limactl delete" in c] == [
        f"limactl delete -f {INSTANCE}",
        f"limactl delete -f {OTHER}",
    ]
    assert f"Deleted {INSTANCE}." in result.output and f"Deleted {OTHER}." in result.output


def test_destroy_without_arguments_yes_still_asks_when_work_is_unsaved(env, monkeypatch):
    two_workspaces(env)
    env.runner.on("status --porcelain", "?? notes.txt\n")
    monkeypatch.setattr(menu, "choose_vms", lambda rows: [("preludian/myapp", "feat-a")])
    result = env.invoke(["destroy", "--yes"], interactive=True, input="n\n")
    assert result.exit_code == 1
    assert "notes.txt" in result.output
    assert "will be lost. Delete 1 VM?" in result.output
    assert not env.runner.find("limactl delete")


def test_destroy_without_arguments_does_not_check_stopped_vms(env, monkeypatch):
    two_workspaces(env)
    monkeypatch.setattr(menu, "choose_vms", lambda rows: [("other/thing", "b")])
    result = env.invoke(["destroy", "--force"], interactive=True)
    assert result.exit_code == 0, result.output
    assert "stopped, so unsaved work in it cannot be checked" in result.output
    assert not env.runner.find("status --porcelain")
    assert env.runner.find(f"limactl delete -f {OTHER}")


def test_destroy_without_arguments_stops_at_the_first_failed_delete(env, monkeypatch):
    two_workspaces(env)
    monkeypatch.setattr(menu, "choose_vms", lambda rows: [("preludian/myapp", "feat-a"), ("other/thing", "b")])
    env.runner.on(f"limactl delete -f {INSTANCE}", returncode=1, stderr="boom")
    result = env.invoke(["destroy", "--force"], interactive=True)
    assert result.exit_code == 1
    assert "error [delete]" in result.output
    assert not env.runner.find(f"limactl delete -f {OTHER}")


def test_destroy_with_one_argument_is_a_usage_error(env):
    result = env.invoke(["destroy", "preludian/myapp"])
    assert result.exit_code == 2
    assert "both PROJECT and WORKSPACE" in result.output


def git_positions(env, host: tuple[str, str], guest: tuple[str, str]) -> None:
    host_repo = env.cfg.developer_dir / "preludian/myapp"
    env.runner.on(f"git -C {host_repo} symbolic-ref -q --short HEAD", host[0] + "\n")
    env.runner.on(f"git -C {host_repo} rev-parse HEAD", host[1] + "\n")
    env.runner.on(f"git -C {WORKDIR} symbolic-ref -q --short HEAD", guest[0] + "\n")
    env.runner.on(f"git -C {WORKDIR} rev-parse HEAD", guest[1] + "\n")


def test_sync_asks_when_vm_repo_has_moved_away_from_hosts(env):
    existing(env)
    git_positions(env, host=("main", "a" * 40), guest=("feat/a", "b" * 40))
    result = env.invoke(["sync", "preludian/myapp", "feat-a"], input="n\n")
    assert result.exit_code == 1
    assert "feat/a" in result.output and "main" in result.output
    assert "HEAD" in result.output
    assert not env.runner.find("--exclude-from=")


def test_sync_does_not_ask_when_vm_repo_matches_hosts(env):
    existing(env)
    git_positions(env, host=("main", "a" * 40), guest=("main", "a" * 40))
    result = env.invoke(["sync", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("--exclude-from=")


def test_sync_skips_the_git_check_when_host_project_is_not_a_repo(env):
    existing(env)
    host_repo = env.cfg.developer_dir / "preludian/myapp"
    env.runner.on(f"git -C {host_repo} rev-parse HEAD", returncode=128, stderr="fatal: not a git repository")
    env.runner.on(f"git -C {WORKDIR} rev-parse HEAD", "b" * 40 + "\n")
    result = env.invoke(["sync", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert env.runner.find("--exclude-from=")


# --- AWS config ------------------------------------------------------------------

AWS_QUESTION = "Copy your AWS config and SSO session (~/.aws) into the VM? [Y/n]"


def with_aws(env, sso: bool = True):
    aws = env.home / ".aws"
    (aws / "sso/cache").mkdir(parents=True)
    (aws / "config").write_text("[profile dev]\nsso_session = acme\n")
    if sso:
        (aws / "sso/cache/a2.json").write_text('{"accessToken": "t"}\n')


def aws_pushes(env):
    return [c for c in env.runner.calls if c.argv[0] == "rsync" and c.argv[-2].endswith("/.aws")]


def test_new_asks_about_aws_and_copies_on_enter(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    # branch prompt (default), AWS question (default yes), shell offer (no)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\n\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert AWS_QUESTION in result.output
    assert "==> AWS config" in result.output
    assert len(aws_pushes(env)) == 1


def test_new_skips_aws_on_no(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\nn\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "==> AWS config" not in result.output
    assert aws_pushes(env) == []


def test_new_asks_before_cloning_and_copies_after_claude_config_before_the_project(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\n\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert result.output.index(AWS_QUESTION) < result.output.index("==> Cloning")
    cmds = env.runner.commands
    # The env home has no .gitconfig, so the first rsync of this shape is the transformed Claude config;
    # git config (when present) and Claude setup run between it and the AWS copy.
    claude_config = index_of(cmds, f"rsync -a -e 'ssh -F /Users/jon/.lima/{INSTANCE}/ssh.config' /")
    aws = cmds.index(aws_pushes(env)[0].command)
    assert claude_config < aws < index_of(cmds, f"limactl shell {INSTANCE} mkdir -p {WORKDIR}")


def test_new_does_not_ask_without_aws_files_and_says_so(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "Copy your AWS" not in result.output
    assert "~/.aws has nothing to copy; skipping AWS config" in result.output
    assert aws_pushes(env) == []


def test_new_treats_an_aws_dir_with_only_cli_cache_as_nothing_to_copy(env):
    env.write_token()
    base_then_clone(env)
    (env.home / ".aws/cli/cache").mkdir(parents=True)
    (env.home / ".aws/cli/cache/role.json").write_text("{}\n")
    result = env.invoke(["new", "preludian/myapp", "feat-a"], input="\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "Copy your AWS" not in result.output
    assert "skipping AWS config" in result.output
    assert aws_pushes(env) == []


def test_new_copies_aws_without_asking_outside_a_terminal(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert "[Y/n]" not in result.output
    assert len(aws_pushes(env)) == 1


def test_new_no_aws_flag_skips_silently(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a", "--no-aws"], input="\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "AWS" not in result.output
    assert aws_pushes(env) == []


def test_new_no_aws_flag_is_silent_even_without_aws_files(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a", "--no-aws"])
    assert result.exit_code == 0, result.output
    assert "AWS" not in result.output


def test_new_aws_flag_copies_without_asking(env):
    env.write_token()
    base_then_clone(env)
    with_aws(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a", "--aws"], input="\nn\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert "Copy your AWS" not in result.output
    assert len(aws_pushes(env)) == 1


def test_new_failure_hint_names_aws_among_what_sync_claude_redoes(env):
    env.write_token()
    base_then_clone(env)
    env.runner.on("--exclude-from=", returncode=23, stderr="rsync error")
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 1
    assert "(token, Claude, git and AWS config)" in result.output


def test_sync_claude_asks_about_aws_and_copies_on_enter(env):
    env.write_token()
    existing(env)
    with_aws(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"], input="\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert AWS_QUESTION in result.output
    assert len(aws_pushes(env)) == 1


def test_sync_claude_no_aws_flag_skips(env):
    env.write_token()
    existing(env)
    with_aws(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a", "--no-aws"], interactive=True)
    assert result.exit_code == 0, result.output
    assert "AWS" not in result.output
    assert aws_pushes(env) == []


def test_sync_claude_copies_aws_without_asking_outside_a_terminal(env):
    env.write_token()
    existing(env)
    with_aws(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert "[Y/n]" not in result.output
    assert len(aws_pushes(env)) == 1


# --- host hooks ----------------------------------------------------------------------


def with_host_hooks(env, *rels):
    """Hook scripts under the fake home plus a settings.json running each; returns their commands."""
    commands = []
    for rel in rels:
        (env.home / rel).parent.mkdir(parents=True, exist_ok=True)
        (env.home / rel).write_text("#!/bin/sh\n")
        commands.append(f"{env.home}/{rel}")
    hooks = {"Stop": [{"hooks": [{"type": "command", "command": c} for c in commands]}]}
    (env.home / ".claude/settings.json").write_text(json.dumps({"hooks": hooks}))
    return commands


def answer_checklist(monkeypatch, answer, on_ask=lambda: None):
    """Stub the hook checklist; returns the list of `ticked` sets it was shown with."""
    asked = []

    def choose_hooks(offered, ticked, home, **kwargs):
        on_ask()
        asked.append(set(ticked))
        return answer

    monkeypatch.setattr(menu, "choose_hooks", choose_hooks)
    return asked


def saved_hooks(env, hooks, skipped=()):
    env.cfg = dataclasses.replace(env.cfg, sync=SyncConfig(hooks=tuple(hooks), hooks_skipped=tuple(skipped)))


def sync_claude_hooks(env, *flags, interactive=True):
    env.write_token()
    existing(env)
    return env.invoke(["sync-claude", "preludian/myapp", "feat-a", "--no-aws", *flags], interactive=interactive)


def script_copies(env):
    return env.runner.find("--relative")


def test_sync_claude_asks_which_hooks_and_saves_both_lists(env, monkeypatch):
    a, b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    asked = answer_checklist(monkeypatch, [a])
    result = sync_claude_hooks(env)
    assert result.exit_code == 0, result.output
    assert asked == [set()]
    sync = load_config().sync
    assert (sync.hooks, sync.hooks_skipped) == ((a,), (b,))
    [copy] = script_copies(env)
    assert ".x/a.sh" in copy.argv and ".x/b.sh" not in copy.argv
    assert f"Saved hooks under [sync] in {config_dir() / 'config.toml'}; run with --hooks to choose again." in (
        result.output
    )


def test_sync_claude_applies_saved_hooks_without_asking(env, monkeypatch):
    a, b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    saved_hooks(env, [a], [b])
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env)
    assert result.exit_code == 0, result.output
    assert asked == []
    [copy] = script_copies(env)
    assert ".x/a.sh" in copy.argv and ".x/b.sh" not in copy.argv


def test_sync_claude_asks_again_when_a_new_hook_appears(env, monkeypatch):
    a, b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    saved_hooks(env, [a])
    asked = answer_checklist(monkeypatch, [a, b])
    result = sync_claude_hooks(env)
    assert result.exit_code == 0, result.output
    assert asked == [{a}]
    assert load_config().sync.hooks == (a, b)


def test_no_hooks_flag_copies_none_and_saves_nothing(env, monkeypatch):
    with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env, "--no-hooks")
    assert result.exit_code == 0, result.output
    assert asked == [] and not script_copies(env)
    assert not (config_dir() / "config.toml").exists()


def test_no_hooks_flag_leaves_saved_hooks_out_this_time(env, monkeypatch):
    a, b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    saved_hooks(env, [a], [b])
    answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env, "--no-hooks")
    assert result.exit_code == 0, result.output
    assert not script_copies(env)


def test_hooks_flag_asks_even_when_the_saved_answer_covers_everything(env, monkeypatch):
    a, b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    saved_hooks(env, [a], [b])
    asked = answer_checklist(monkeypatch, [b])
    result = sync_claude_hooks(env, "--hooks")
    assert result.exit_code == 0, result.output
    assert asked == [{a}]
    sync = load_config().sync
    assert (sync.hooks, sync.hooks_skipped) == ((b,), (a,))


def test_outside_a_terminal_hooks_are_never_asked(env, monkeypatch):
    with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env, interactive=False)
    assert result.exit_code == 0, result.output
    assert asked == [] and not script_copies(env)


def test_outside_a_terminal_saved_hooks_still_apply(env, monkeypatch):
    a, _b = with_host_hooks(env, ".x/a.sh", ".x/b.sh")
    saved_hooks(env, [a])
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env, "--hooks", interactive=False)
    assert result.exit_code == 0, result.output
    assert asked == []
    [copy] = script_copies(env)
    assert ".x/a.sh" in copy.argv and ".x/b.sh" not in copy.argv


def test_no_question_when_no_hook_is_offered(env, monkeypatch):
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env)
    assert result.exit_code == 0, result.output
    assert asked == []


def test_cancelling_the_hook_checklist_aborts(env, monkeypatch):
    with_host_hooks(env, ".x/a.sh")
    answer_checklist(monkeypatch, None)
    result = sync_claude_hooks(env)
    assert result.exit_code == 1
    assert not env.runner.find("limactl shell")
    assert not (config_dir() / "config.toml").exists()


def test_saving_hooks_keeps_entries_the_host_no_longer_has(env, monkeypatch):
    [a] = with_host_hooks(env, ".x/a.sh")
    saved_hooks(env, ["gone-a"], ["gone-b"])
    answer_checklist(monkeypatch, [a])
    result = sync_claude_hooks(env)
    assert result.exit_code == 0, result.output
    sync = load_config().sync
    assert (sync.hooks, sync.hooks_skipped) == ((a, "gone-a"), ("gone-b",))


def test_new_asks_about_hooks_before_the_clone(env, monkeypatch):
    [a] = with_host_hooks(env, ".x/a.sh")
    clones_when_asked = []
    answer_checklist(monkeypatch, [a], on_ask=lambda: clones_when_asked.append(len(env.runner.find("limactl clone"))))
    env.write_token()
    base_then_clone(env)
    args = ["new", "preludian/myapp", "feat-a", "--no-branch", "--no-aws"]
    result = env.invoke(args, input="n\n", interactive=True)
    assert result.exit_code == 0, result.output
    assert clones_when_asked == [0]
    assert env.runner.find("limactl clone")
    assert len(script_copies(env)) == 1


# --- PROJECT WORKSPACE left out: pick the VM from the menu --------------------------


def one_running_one_stopped(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Running"), (OTHER, "Stopped")))
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    write_record(OTHER, "other/thing", "thing", "b")


def pick_from_menu(monkeypatch, choice):
    """Stub the VM menu; returns the list of (rows, kwargs) it was shown with."""
    seen = []
    monkeypatch.setattr(menu, "choose_vm", lambda rows, **kwargs: seen.append((rows, kwargs)) or choice)
    return seen


def test_stop_without_arguments_stops_the_vm_picked_in_the_menu(env, monkeypatch):
    two_running(env)
    seen = pick_from_menu(monkeypatch, ("other/thing", "b"))
    result = env.invoke(["stop"], interactive=True)
    assert result.exit_code == 0, result.output
    assert seen[0][1] == {}
    assert f"limactl stop {OTHER}" in env.runner.commands
    assert f"limactl stop {INSTANCE}" not in env.runner.commands


def test_stop_without_arguments_shows_the_menu_even_for_a_single_running_vm(env, monkeypatch):
    one_running_one_stopped(env)
    seen = pick_from_menu(monkeypatch, ("preludian/myapp", "feat-a"))
    result = env.invoke(["stop"], interactive=True)
    assert result.exit_code == 0, result.output
    assert len(seen) == 1
    assert f"limactl stop {INSTANCE}" in env.runner.commands


def test_start_without_arguments_offers_the_stopped_vms(env, monkeypatch):
    one_running_one_stopped(env)
    seen = pick_from_menu(monkeypatch, ("other/thing", "b"))
    result = env.invoke(["start"], interactive=True)
    assert result.exit_code == 0, result.output
    assert seen[0][1] == {"running": False}
    assert f"limactl start --tty=false {OTHER}" in env.runner.commands


def test_start_without_arguments_errors_when_every_vm_runs(env, monkeypatch):
    two_running(env)
    seen = pick_from_menu(monkeypatch, None)
    result = env.invoke(["start"], interactive=True)
    assert result.exit_code == 1
    assert "error [start]: no stopped workspace VMs" in result.output
    assert seen == []
    assert not env.runner.find("limactl start")


def test_stop_without_arguments_errors_when_no_vm_runs(env):
    env.runner.on("limactl list --json", lima_list(("dev-base", "Stopped"), (INSTANCE, "Stopped")))
    write_record(INSTANCE, "preludian/myapp", "myapp", "feat-a")
    result = env.invoke(["stop"], interactive=True)
    assert result.exit_code == 1
    assert "error [stop]: no running workspace VMs" in result.output
    assert "preludian/myapp  feat-a  Stopped" in result.output


def test_sync_without_arguments_syncs_the_vm_picked_in_the_menu(env, monkeypatch):
    two_running(env)
    (env.cfg.developer_dir / "other/thing").mkdir(parents=True)
    pick_from_menu(monkeypatch, ("other/thing", "b"))
    result = env.invoke(["sync"], interactive=True)
    assert result.exit_code == 0, result.output
    [copy] = env.runner.find("--exclude-from=")
    assert f"lima-{OTHER}:" in copy.command


def test_sync_claude_without_arguments_pushes_to_the_vm_picked_in_the_menu(env, monkeypatch):
    two_running(env)
    env.write_token()
    pick_from_menu(monkeypatch, ("other/thing", "b"))
    result = env.invoke(["sync-claude", "--no-aws"], interactive=True)
    assert result.exit_code == 0, result.output
    [copy] = env.runner.find("--copy-unsafe-links")
    assert f"lima-{OTHER}:" in copy.command


def test_cancelling_the_menu_aborts_the_command(env, monkeypatch):
    two_running(env)
    pick_from_menu(monkeypatch, None)
    result = env.invoke(["stop"], interactive=True)
    assert result.exit_code == 1
    assert not env.runner.find("limactl stop")


def test_outside_a_terminal_the_only_candidate_is_used(env):
    one_running_one_stopped(env)
    result = env.invoke(["stop"], interactive=False)
    assert result.exit_code == 0, result.output
    assert "preludian/myapp feat-a" in result.output
    assert f"limactl stop {INSTANCE}" in env.runner.commands


def test_outside_a_terminal_several_candidates_are_listed(env):
    two_running(env)
    result = env.invoke(["stop"], interactive=False)
    assert result.exit_code == 1
    assert "error [stop]: several workspace VMs are running:" in result.output
    assert "name one: lima-ai stop PROJECT WORKSPACE" in result.output
    assert not env.runner.find("limactl stop")


@pytest.mark.parametrize("command", ["sync", "sync-claude", "start", "stop"])
def test_one_argument_is_a_usage_error(env, command):
    result = env.invoke([command, "preludian/myapp"])
    assert result.exit_code == 2
    assert "both PROJECT and WORKSPACE" in result.output


def test_hooks_flag_says_so_when_no_hook_is_offered(env, monkeypatch):
    asked = answer_checklist(monkeypatch, [])
    result = sync_claude_hooks(env, "--hooks")
    assert result.exit_code == 0, result.output
    assert asked == []
    assert "--hooks: no host hook to choose from" in result.output


def test_hooks_help_says_which_flag_asks(env):
    result = env.invoke(["sync-claude", "--help"])
    text = " ".join(result.output.split())
    assert "--hooks shows the hook checklist again" in text
    assert "--no-hooks copies none this time and saves nothing" in text


POST_CREATE = ('limactl copy ~/.claude-display/hook.env "$LIMA_AI_VM":.claude-display/hook.env', "echo 'second one'")


def with_post_create(env, commands=POST_CREATE):
    from lima_ai.config import NewConfig

    env.cfg = dataclasses.replace(env.cfg, new=NewConfig(post_create=tuple(commands)))


def post_create_calls(env):
    return [call for call in env.runner.calls if call.argv[0] == "env" and f"LIMA_AI_VM={INSTANCE}" in call.argv]


def test_new_runs_the_post_create_commands_in_order_once_the_vm_is_filled(env):
    env.write_token()
    base_then_clone(env)
    with_post_create(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    calls = post_create_calls(env)
    variables = [
        f"LIMA_AI_VM={INSTANCE}",
        "LIMA_AI_PROJECT=preludian/myapp",
        "LIMA_AI_WORKSPACE=feat-a",
        f"LIMA_AI_FQDN=lima-{INSTANCE}.local",
    ]
    # Each command reaches bash as one argument, as written in config.toml, behind a line that sends
    # its stdout to stderr: lima-ai's own stdout carries its closing lines only.
    assert [call.argv for call in calls] == [
        ["env", *variables, "bash", "-c", "exec >&2\n" + command] for command in POST_CREATE
    ]
    # They own the terminal: a command that prompts or reports progress is seen while it runs.
    assert all(call.interactive for call in calls)
    cmds = env.runner.commands
    assert cmds.index(calls[0].command) > max(i for i, c in enumerate(cmds) if c.startswith("rsync "))
    assert result.output.index("==> Post-create commands") < result.output.index("Open it with:")


def test_new_without_post_create_commands_runs_none(env):
    env.write_token()
    base_then_clone(env)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert not [call for call in env.runner.calls if call.argv[0] == "env"]
    assert "Post-create" not in result.output


def test_a_failing_post_create_command_stops_the_rest_and_keeps_the_vm(env):
    env.write_token()
    base_then_clone(env)
    with_post_create(env)
    env.runner.on("limactl copy", returncode=3)
    result = env.invoke(["new", "preludian/myapp", "feat-a"])
    assert result.exit_code != 0
    assert len(post_create_calls(env)) == 1  # the second command did not run
    assert "error [post-create]" in result.output
    assert POST_CREATE[0] in result.output and "(exit 3)" in result.output
    assert f"{INSTANCE} is ready and kept" in result.output
    assert "Backups: /backups in the VM" in result.output  # the VM is usable: the notice still shows
    assert "lima-ai shell preludian/myapp feat-a" in result.output
    assert "destroy" not in result.output


def test_sync_claude_runs_no_post_create_command(env):
    env.write_token()
    existing(env)
    with_post_create(env)
    result = env.invoke(["sync-claude", "preludian/myapp", "feat-a"])
    assert result.exit_code == 0, result.output
    assert post_create_calls(env) == []
