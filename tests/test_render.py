import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from lima_ai import __version__
from lima_ai.config import Config, SyncConfig, VmConfig, load_config
from lima_ai.render import (
    GUEST_BACKUPS,
    PROVISION,
    guest_script,
    render_base,
    render_env,
    render_hook_starter,
    render_instance_file,
    render_template,
    rsync_excludes,
)


@pytest.fixture
def cfg() -> Config:
    return load_config(Path("/nonexistent/config.toml"))


def test_template_is_valid_yaml_without_jinja_or_lima_placeholders(cfg):
    text = render_template(cfg)
    assert "{{" not in text and "{%" not in text
    assert isinstance(yaml.safe_load(text), dict)


def test_template_core_settings(cfg):
    doc = yaml.safe_load(render_template(cfg))
    assert doc["minimumLimaVersion"] == "2.0.0"
    assert doc["base"] == ["template:_images/ubuntu-26.04"]
    assert doc["vmType"] == "vz"
    assert (doc["cpus"], doc["memory"], doc["disk"]) == (4, "8GiB", "60GiB")
    assert doc["vmOpts"]["vz"]["rosetta"] == {"enabled": True, "binfmt": True}
    assert doc["networks"] == [{"vzNAT": True}]
    assert doc["mountType"] == "virtiofs"
    assert doc["containerd"] == {"system": False, "user": False}
    assert doc["ssh"]["forwardAgent"] is True


def test_every_port_forward_to_host_localhost_is_ignored(cfg):
    doc = yaml.safe_load(render_template(cfg))
    assert doc["portForwards"] == [{"guestIP": "0.0.0.0", "guestPortRange": [1, 65535], "proto": "any", "ignore": True}]


def test_mounts_developer_dir_read_only_and_backups_writable(cfg):
    doc = yaml.safe_load(render_template(cfg))
    assert GUEST_BACKUPS == "/backups"
    assert doc["mounts"] == [
        {"location": str(cfg.developer_dir), "writable": False},
        {"location": str(cfg.backups_dir), "mountPoint": "/backups", "writable": True},
    ]


def test_vm_and_path_config_flow_into_template(tmp_path):
    cfg = Config(
        developer_dir=tmp_path / "dev dir",
        backups_dir=tmp_path / "bk",
        vm=VmConfig(cpus=2, memory="4GiB", disk="30GiB", ubuntu_release="24.04"),
    )
    doc = yaml.safe_load(render_template(cfg))
    assert doc["base"] == ["template:_images/ubuntu-24.04"]
    assert (doc["cpus"], doc["memory"], doc["disk"]) == (2, "4GiB", "30GiB")
    assert doc["mounts"][0]["location"] == str(tmp_path / "dev dir")


def test_provision_entries_in_order_with_modes(cfg):
    doc = yaml.safe_load(render_template(cfg))
    entries = [(p["mode"], p["file"]["url"]) for p in doc["provision"]]
    assert entries == [
        ("system", "provision/10-system.sh"),
        ("system", "provision/20-docker.sh"),
        ("user", "provision/30-node.sh"),
        ("user", "provision/40-rust.sh"),
        ("user", "provision/50-claude.sh"),
        ("user", "provision/60-rtk.sh"),
        ("system", "provision/70-docker-backup.sh"),
        ("system", "provision/80-aws.sh"),
    ]
    assert [name for name, _ in PROVISION] == [url.removeprefix("provision/") for _, url in entries]


def test_render_base_writes_template_and_every_referenced_script(cfg, tmp_path):
    dest = tmp_path / "base"
    yaml_path = render_base(cfg, dest)
    assert yaml_path == dest / "dev-base.yaml"
    doc = yaml.safe_load(yaml_path.read_text())
    for entry in doc["provision"]:
        script = dest / entry["file"]["url"]
        assert script.is_file()
        text = script.read_text()
        assert text.startswith("#!/bin/bash\n")
        assert "set -euo pipefail" in text
        assert "{{" not in text and "{%" not in text
    assert not list(dest.rglob("*.j2"))


def test_render_base_replaces_stale_files(cfg, tmp_path):
    dest = tmp_path / "base"
    (dest / "provision").mkdir(parents=True)
    (dest / "provision/99-stale.sh").write_text("old")
    render_base(cfg, dest)
    assert not (dest / "provision/99-stale.sh").exists()


def test_provision_scripts_check_and_write_their_markers(cfg, tmp_path):
    render_base(cfg, tmp_path)
    for name, mode in PROVISION:
        text = (tmp_path / "provision" / name).read_text()
        step = name.removesuffix(".sh")
        marker_dir = "/var/lib/lima-ai" if mode == "system" else "$HOME/.local/state/lima-ai"
        assert f'marker="{marker_dir}/{step}.done"' in text
        assert '[ -e "$marker" ] && exit 0' in text
        assert text.rstrip().endswith('touch "$marker"')


def test_pinned_versions_and_checksums_are_rendered(cfg, tmp_path):
    render_base(cfg, tmp_path)
    rtk = (tmp_path / "provision/60-rtk.sh").read_text()
    assert "releases/download/v0.49.0/" in rtk
    assert "rtk-aarch64-unknown-linux-gnu.tar.gz" in rtk
    assert cfg.versions.rtk_sha256 in rtk
    assert "sha256sum -c" in rtk
    backup = (tmp_path / "provision/70-docker-backup.sh").read_text()
    assert "releases/download/v0.4.0/" in backup
    assert "docker-backup-0.4.0-aarch64-unknown-linux-musl" in backup
    assert cfg.versions.docker_backup_sha256 in backup
    assert "sha256sum -c" in backup
    node = (tmp_path / "provision/30-node.sh").read_text()
    assert "fnm install 24" in node
    aws = (tmp_path / "provision/80-aws.sh").read_text()
    assert "https://awscli.amazonaws.com/awscli-exe-linux-aarch64-2.39.6.zip" in aws
    assert cfg.versions.aws_cli_sha256 in aws
    assert "./aws/install --update" in aws
    assert (
        "https://s3.amazonaws.com/session-manager-downloads/plugin/1.2.896.0/ubuntu_arm64/session-manager-plugin.deb"
        in aws
    )
    assert cfg.versions.ssm_plugin_sha256 in aws
    assert aws.count("sha256sum -c") == 2
    assert "dpkg -i" in aws


def test_system_script_configures_avahi_for_lima0(cfg, tmp_path):
    render_base(cfg, tmp_path)
    text = (tmp_path / "provision/10-system.sh").read_text()
    for package in ["avahi-daemon", "libnss-mdns", "ripgrep", "rsync", "build-essential", "fzf", "lazygit"]:
        assert package in text
    assert "allow-interfaces=lima0" in text
    assert "use-ipv6=no" in text


def test_system_script_closes_chronys_udp_command_port(cfg, tmp_path):
    # Lima forwards UDP listeners that exist when its agent connects to host
    # ports despite the ignore rule; chronyd's localhost:323 is the only one.
    render_base(cfg, tmp_path)
    text = (tmp_path / "provision/10-system.sh").read_text()
    assert "cmdport 0" in text
    assert "/etc/chrony/conf.d/" in text


def test_claude_script_sets_up_the_shell(cfg, tmp_path):
    render_base(cfg, tmp_path)
    text = (tmp_path / "provision/50-claude.sh").read_text()
    assert "alias cc='claude --dangerously-skip-permissions'" in text
    assert ".config/lima-ai/env" in text
    # The installer creates ~/.claude.json itself, so onboarding is marked done per VM instead.
    assert ".claude.json" not in text


def test_claude_setup_script_marks_onboarding_done_and_wires_rtk():
    text = guest_script("lima-ai-claude-setup")
    assert "jq '.hasCompletedOnboarding = true'" in text
    assert "rtk init -g --auto-patch" in text
    assert "</dev/null" in text  # rtk must not read the script's stdin


def run_claude_setup(tmp_path, claude_md: str | None = None, times: int = 1):
    """Run lima-ai-claude-setup under a throwaway HOME with a do-nothing rtk; returns the guest ~/.claude."""
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True, exist_ok=True)
    rtk = home / ".local/bin/rtk"
    rtk.write_text("#!/bin/sh\nexit 0\n")
    rtk.chmod(0o755)
    claude = home / ".claude"
    if claude_md is not None:
        claude.mkdir(exist_ok=True)
        (claude / "CLAUDE.md").write_text(claude_md)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    for _ in range(times):
        subprocess.run(["bash", "-c", guest_script("lima-ai-claude-setup")], env=env, check=True)
    return claude


def test_claude_setup_writes_the_vm_note(tmp_path):
    note = (run_claude_setup(tmp_path, "# mine\n") / "LIMA_AI.md").read_text()
    assert "lima-ai workspace VM" in note
    assert "`0.0.0.0`" in note
    assert "`lima-ai-info --fqdn`" in note
    assert "Do not edit project configuration" in " ".join(note.split())


def test_claude_setup_note_points_to_port_forward_for_localhost(tmp_path):
    note = " ".join((run_claude_setup(tmp_path, "# mine\n") / "LIMA_AI.md").read_text().split())
    assert "`lima-ai port-forward <project> <workspace> <port>` on their Mac" in note
    assert "You cannot run it from inside this VM" in note
    assert "OAuth" in note


def test_claude_setup_references_the_note_from_claude_md(tmp_path):
    claude = run_claude_setup(tmp_path, "# mine\n")
    assert (claude / "CLAUDE.md").read_text() == "# mine\n@LIMA_AI.md\n"


def test_claude_setup_puts_the_reference_on_its_own_line(tmp_path):
    claude = run_claude_setup(tmp_path, "# mine")  # no trailing newline
    assert (claude / "CLAUDE.md").read_text() == "# mine\n@LIMA_AI.md\n"


def test_claude_setup_references_the_note_only_once(tmp_path):
    claude = run_claude_setup(tmp_path, "# mine\n", times=2)
    assert (claude / "CLAUDE.md").read_text().count("@LIMA_AI.md") == 1


def test_claude_setup_references_the_note_from_a_read_only_claude_md(tmp_path):
    """rsync keeps the host file's mode, and some dotfile managers make CLAUDE.md read-only."""
    claude = tmp_path / "home/.claude"
    claude.mkdir(parents=True)
    (claude / "CLAUDE.md").write_text("# mine\n")
    (claude / "CLAUDE.md").chmod(0o444)
    run_claude_setup(tmp_path)
    assert (claude / "CLAUDE.md").read_text() == "# mine\n@LIMA_AI.md\n"


def test_claude_setup_replaces_a_claude_md_link_that_points_nowhere(tmp_path):
    """A host CLAUDE.md linked to a file the VM does not receive arrives as a dangling link."""
    claude = tmp_path / "home/.claude"
    claude.mkdir(parents=True)
    (claude / "CLAUDE.md").symlink_to("shared/CLAUDE.md")
    run_claude_setup(tmp_path)
    assert (claude / "CLAUDE.md").read_text() == "@LIMA_AI.md\n"


def test_claude_setup_creates_claude_md_when_the_host_has_none(tmp_path):
    claude = run_claude_setup(tmp_path)
    assert (claude / "CLAUDE.md").read_text() == "@LIMA_AI.md\n"


def test_guest_scripts_are_available(cfg):
    verify = guest_script("verify-base.sh")
    for check in [
        "hello-world",
        "node -v",
        "cargo -V",
        "claude --version",
        "rtk --version",
        "rg --version",
        "fzf --version",
        "lazygit --version",
        "docker compose version",
        "docker-backup --version",
        "docker-backup doctor",
        "aws --version",
        "session-manager-plugin --version",
        "test -w /backups",
        "avahi-daemon --check",
    ]:
        assert check in verify
    seal = guest_script("seal-base.sh")
    for step in [
        "docker system prune -af",
        "/etc/machine-id",
        "/var/lib/dbus/machine-id",
        "/etc/ssh/ssh_host_",
        "ssh-keygen -A",
        "apt-get clean",
    ]:
        assert step in seal


def test_rsync_excludes_default_list_plus_extras(tmp_path):
    cfg = Config(sync=SyncConfig(extra_excludes=("*.sqlite",)))
    lines = rsync_excludes(cfg).splitlines()
    for pattern in [
        "node_modules/",
        "target/",
        ".venv/",
        "venv/",
        "__pycache__/",
        "dist/",
        "build/",
        ".next/",
        ".nuxt/",
        ".turbo/",
        ".cache/",
        ".DS_Store",
    ]:
        assert pattern in lines
    assert lines[-1] == "*.sqlite"
    assert ".git/" not in lines and not any(line.startswith(".env") for line in lines)


def test_env_file_exports_quoted_token():
    assert render_env("sk-ant-oat01-abc") == "export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-abc\n"
    assert render_env("a'b c") == "export CLAUDE_CODE_OAUTH_TOKEN='a'\"'\"'b c'\n"


def test_instance_file_exports_shell_quoted_values():
    text = render_instance_file("clients/acme shop", "feat-a", "work/acme-shop", "2026-11-01T14:03:22Z")
    assert text == (
        "LIMA_AI_PROJECT='clients/acme shop'\n"
        "LIMA_AI_WORKSPACE=feat-a\n"
        "LIMA_AI_WORKDIR=work/acme-shop\n"
        "LIMA_AI_CREATED_AT=2026-11-01T14:03:22Z\n"
    )


def test_instance_file_round_trips_through_bash(tmp_path):
    """The file is sourced by lima-ai-info, so quoting must survive a project path with a quote in it."""
    path = tmp_path / "instance"
    path.write_text(render_instance_file("it's/here", "feat-a", "work/here", "unknown"))
    result = subprocess.run(
        ["bash", "-c", '. "$1" && printf "%s|%s" "$LIMA_AI_PROJECT" "$LIMA_AI_CREATED_AT"', "_", str(path)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "it's/here|unknown"


def utf8_locale() -> str:
    """A UTF-8 locale this host has, so bash counts characters the way a terminal shows them."""
    known = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split()
    for name in ("C.UTF-8", "C.utf8", "en_US.UTF-8", "en_US.utf8"):
        if name in known:
            return name
    pytest.skip("no UTF-8 locale installed")


def guest_home(tmp_path, instance_file: bool = True, repo: str = "branch", project: str = "preludian/myapp"):
    """A throwaway guest HOME and a bin of stubs. repo: 'branch', 'detached', 'none' or 'parent' (HOME is the repo)."""
    home = tmp_path / "home"
    (home / ".config/lima-ai").mkdir(parents=True)
    if instance_file:
        (home / ".config/lima-ai/instance").write_text(
            f"LIMA_AI_PROJECT={project}\nLIMA_AI_WORKSPACE=feat-a\n"
            "LIMA_AI_WORKDIR=work/myapp\nLIMA_AI_CREATED_AT=2026-11-01T14:03:22Z\n"
        )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "hostname").write_text("#!/bin/sh\necho lima-dev-myapp-feat-a\n")
    (fake_bin / "ip").write_text(
        "#!/bin/sh\necho '3: lima0    inet 192.168.64.8/24 brd 192.168.64.255 scope global lima0'\n"
    )
    for stub in ("hostname", "ip"):
        (fake_bin / stub).chmod(0o755)
    workdir = home / "work/myapp"
    workdir.mkdir(parents=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(workdir)]
    if repo in ("branch", "detached"):
        subprocess.run([*git, "init", "-q", "-b", "feat-a"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    if repo == "detached":
        subprocess.run([*git, "checkout", "-q", "--detach"], check=True)
    if repo == "parent":
        subprocess.run([*git[:-1], str(home), "init", "-q", "-b", "main"], check=True)
    return home, {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(home)}


def info_card(
    tmp_path,
    instance_file: bool = True,
    repo: str = "branch",
    project: str = "preludian/myapp",
    locale: str | None = None,
):
    """Run lima-ai-info under a throwaway HOME (see guest_home)."""
    _, env = guest_home(tmp_path, instance_file, repo, project)
    if locale:
        env["LC_ALL"] = locale
    return subprocess.run(["bash", "-c", guest_script("lima-ai-info")], env=env, capture_output=True, text=True)


def info_with_args(tmp_path, *args, instance_file: bool = True):
    """Run lima-ai-info with arguments under a throwaway HOME (see guest_home)."""
    _, env = guest_home(tmp_path, instance_file)
    argv = ["bash", "-c", guest_script("lima-ai-info"), "lima-ai-info", *args]
    return subprocess.run(argv, env=env, capture_output=True, text=True)


def test_lima_ai_info_fqdn_prints_only_the_name(tmp_path):
    result = info_with_args(tmp_path, "--fqdn")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "lima-dev-myapp-feat-a.local\n"


def test_lima_ai_info_fqdn_needs_no_instance_file(tmp_path):
    result = info_with_args(tmp_path, "--fqdn", instance_file=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "lima-dev-myapp-feat-a.local\n"


def test_lima_ai_info_rejects_unknown_arguments(tmp_path):
    result = info_with_args(tmp_path, "--nope")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "usage: lima-ai-info [--fqdn]" in result.stderr


def test_lima_ai_info_prints_the_card(tmp_path):
    result = info_card(tmp_path)
    assert result.returncode == 0, result.stderr
    # The longest row is the FQDN one (39 characters), so the box is 43 wide.
    assert result.stdout.startswith(
        "+-----------------------------------------+\n"
        "| LIMA-AI - Instance Details              |\n"
        "+-----------------------------------------+\n"
        "| Project:    preludian/myapp             |\n"
        "| Workspace:  feat-a                      |\n"
        "| FQDN:       lima-dev-myapp-feat-a.local |\n"
        "| IP:         192.168.64.8                |\n"
        "| Created at: 2026-11-01T14:03:22Z        |\n"
        "| Git branch: feat-a                      |\n"
        "+-----------------------------------------+\n"
        "\n"
    )


def test_lima_ai_info_follows_the_card_with_tips(tmp_path):
    result = info_card(tmp_path)
    assert result.returncode == 0, result.stderr
    tips = result.stdout.split("+\n\n", 1)[1]
    assert re.match(
        r"\* This is an Ubuntu[^\n]* box\. Install whatever you want; Claude may install things here too\.", tips
    )
    assert "* Run `cc` for Claude Code with permissions skipped (claude --dangerously-skip-permissions)." in tips
    assert "* Installed here: " in tips
    assert "* rtk trims the command output Claude reads. See what it saved with `rtk gain`." in tips
    assert "* Print this again with `lima-ai-info`." in tips


FORWARD_TIP = (
    "* To open an app from this VM on your Mac's localhost, run this on your Mac (the host), "
    "not in this VM: `lima-ai port-forward {names} 3000`"
)


def test_lima_ai_info_tip_gives_the_port_forward_command_to_run_on_the_host(tmp_path):
    result = info_card(tmp_path)
    assert result.returncode == 0, result.stderr
    tips = result.stdout.split("+\n\n", 1)[1].splitlines()
    assert tips[-2] == FORWARD_TIP.format(names="preludian/myapp feat-a")
    assert tips[-1] == "* Print this again with `lima-ai-info`."


def test_lima_ai_info_forward_tip_can_be_pasted_for_a_project_path_with_a_space(tmp_path):
    home, env = guest_home(tmp_path)
    (home / ".config/lima-ai/instance").write_text(
        render_instance_file("my app/site", "feat-a", "work/myapp", "2026-11-01T14:03:22Z")
    )
    result = subprocess.run(["bash", "-c", guest_script("lima-ai-info")], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stdout.splitlines() if "lima-ai port-forward" in line)
    assert shlex.split(line.split("`")[1]) == ["lima-ai", "port-forward", "my app/site", "feat-a", "3000"]


def tools_card(tmp_path, on_path: dict[str, str] | None = None, in_home: dict[str, str] | None = None):
    """Run lima-ai-info with a PATH that holds only the stubs in on_path plus what the script itself needs.

    in_home maps a HOME-relative bin directory to a stub placed there, off PATH. Each stub prints
    its value when asked for a version.
    """
    home, env = guest_home(tmp_path)
    system = tmp_path / "system"
    system.mkdir()
    for tool in ("sed", "head", "tr", "git", "cat", "uname"):
        (system / tool).symlink_to(shutil.which(tool))
    fake_bin = tmp_path / "bin"
    for name, version in (on_path or {}).items():
        (fake_bin / name).write_text(f"#!/bin/sh\necho '{version}'\n")
        (fake_bin / name).chmod(0o755)
    for relative, version in (in_home or {}).items():
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho '{version}'\n")
        path.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{system}"
    bash = shutil.which("bash")
    return subprocess.run([bash, "-c", guest_script("lima-ai-info")], env=env, capture_output=True, text=True)


def test_lima_ai_info_lists_only_the_tools_it_finds_in_a_fixed_order(tmp_path):
    result = tools_card(tmp_path, on_path={"rtk": "rtk 0.3.0", "docker": "Docker version 28", "rg": "ripgrep 14"})
    assert result.returncode == 0, result.stderr
    assert "* Installed here: docker, git, rg, rtk.\n" in result.stdout


def test_lima_ai_info_shows_the_node_major_version(tmp_path):
    result = tools_card(tmp_path, on_path={"node": "v24.1.0"})
    assert result.returncode == 0, result.stderr
    assert "* Installed here: git, node 24.\n" in result.stdout


def test_lima_ai_info_lists_the_aws_tools_last(tmp_path):
    result = tools_card(
        tmp_path,
        on_path={
            "docker-backup": "docker-backup 0.4.0",
            "aws": "aws-cli/2.39.6",
            "session-manager-plugin": "1.2.896.0",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "* Installed here: git, docker-backup, aws, session-manager-plugin.\n" in result.stdout


def test_lima_ai_info_finds_tools_in_the_guest_homes_own_bins_off_path(tmp_path):
    """The host runs the script through a non-interactive shell, where ~/.bashrc has not extended PATH."""
    result = tools_card(
        tmp_path,
        in_home={
            ".local/bin/claude": "2.0.0",
            ".cargo/bin/cargo": "cargo 1.90.0",
            ".local/share/fnm/aliases/default/bin/node": "v24.1.0",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "* Installed here: git, node 24, cargo, claude.\n" in result.stdout


def card_lines(stdout: str) -> list[str]:
    """The boxed card alone: everything before the blank line that starts the tips."""
    return stdout.split("\n\n", 1)[0].splitlines()


def test_lima_ai_info_widens_the_box_to_the_longest_row(tmp_path):
    result = info_card(tmp_path, project="clients/a-rather-long-customer-name/their-application")
    assert result.returncode == 0, result.stderr
    lines = card_lines(result.stdout)
    assert len({len(line) for line in lines}) == 1
    assert lines[3] == "| Project:    clients/a-rather-long-customer-name/their-application |"


def test_lima_ai_info_keeps_the_box_aligned_for_a_non_ascii_project(tmp_path):
    result = info_card(tmp_path, project="clientes/coração", locale=utf8_locale())
    assert result.returncode == 0, result.stderr
    lines = card_lines(result.stdout)
    assert len({len(line) for line in lines}) == 1
    assert lines[3] == "| Project:    clientes/coração            |"


def test_lima_ai_info_reports_detached_head(tmp_path):
    result = info_card(tmp_path, repo="detached")
    assert result.returncode == 0, result.stderr
    assert "Git branch: (detached HEAD)" in result.stdout


def test_lima_ai_info_reports_a_workdir_without_git(tmp_path):
    result = info_card(tmp_path, repo="none")
    assert result.returncode == 0, result.stderr
    assert "Git branch: no git repository" in result.stdout


def test_lima_ai_info_ignores_a_repository_above_the_workdir(tmp_path):
    result = info_card(tmp_path, repo="parent")
    assert result.returncode == 0, result.stderr
    assert "Git branch: no git repository" in result.stdout


def test_lima_ai_info_fails_clearly_without_an_instance_file(tmp_path):
    result = info_card(tmp_path, instance_file=False)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "no instance file; run lima-ai sync-claude from the host" in result.stderr


@pytest.mark.skipif(shutil.which("limactl") is None, reason="limactl not installed")
def test_rendered_template_passes_limactl_validate(cfg, tmp_path):
    yaml_path = render_base(cfg, tmp_path)
    result = subprocess.run(["limactl", "validate", str(yaml_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- lima-ai-prompt.sh ---------------------------------------------------------------

ANSI = re.compile("\x1b\\[[0-9;]*m|[\x01\x02]")


def prompt_session(
    tmp_path,
    commands: str,
    instance_file: bool = True,
    repo: str = "branch",
    ps1: str = "stock> ",
    info_script: bool = False,
    env_extra: dict[str, str] | None = None,
):
    """Feed commands to an interactive bash whose rc file is lima-ai-prompt.sh; return everything it printed.

    Interactive bash prints each expanded prompt to stderr even when stdin is a pipe, so the output
    holds the prompts as a user would see them, colors included.
    """
    home, env = guest_home(tmp_path, instance_file, repo)
    # Debian's bash reads /etc/bash.bashrc, which sets PS1, before the rc file; a PS1 in the
    # environment would be overridden there, so the rc file sets the stock prompt itself.
    rc = tmp_path / "rc"
    rc.write_text(f"PS1={shlex.quote(ps1)}\n" + guest_script("lima-ai-prompt.sh"))
    env["BASH_SILENCE_DEPRECATION_WARNING"] = "1"
    env.update(env_extra or {})
    if info_script:
        # A stand-in for the installed lima-ai-info: the prompt only has to run it.
        (home / ".local/bin").mkdir(parents=True)
        (home / ".local/bin/lima-ai-info").write_text("#!/bin/sh\necho GREETING\n")
        (home / ".local/bin/lima-ai-info").chmod(0o755)
    result = subprocess.run(
        ["bash", "--noediting", "--rcfile", str(rc), "-i"],
        input=commands,
        env=env,
        capture_output=True,
        text=True,
        cwd=home,
    )
    return result.stdout + result.stderr


def test_lima_ai_prompt_shows_vm_workspace_folder_and_branch(tmp_path):
    output = prompt_session(tmp_path, "cd ~/work/myapp\nexit\n")
    assert "l-ai lima-dev-myapp-feat-a.local feat-a ~/work/myapp (feat-a)$ exit" in ANSI.sub("", output)


def test_lima_ai_prompt_colors_every_segment(tmp_path):
    output = prompt_session(tmp_path, "cd ~/work/myapp\nexit\n")
    assert (
        "\x1b[1;33ml-ai\x1b[0m \x1b[36mlima-dev-myapp-feat-a.local\x1b[0m \x1b[1;35mfeat-a\x1b[0m "
        "\x1b[34m~/work/myapp\x1b[0m\x1b[32m (feat-a)\x1b[0m$ exit"
    ) in output.replace("\x01", "").replace("\x02", "")


def test_lima_ai_prompt_drops_the_branch_outside_a_repository(tmp_path):
    output = prompt_session(tmp_path, "cd ~\nexit\n", repo="none")
    assert "l-ai lima-dev-myapp-feat-a.local feat-a ~$ exit" in ANSI.sub("", output)


def test_lima_ai_prompt_shows_the_commit_when_head_is_detached(tmp_path):
    output = prompt_session(tmp_path, "cd ~/work/myapp\nexit\n", repo="detached")
    assert re.search(r"feat-a ~/work/myapp \([0-9a-f]{7,}\)\$ exit", ANSI.sub("", output))


def test_lima_ai_prompt_keeps_the_stock_prompt_without_an_instance_file(tmp_path):
    output = prompt_session(tmp_path, "exit\n", instance_file=False)
    assert "stock> exit" in output
    assert "l-ai" not in output


def test_lima_ai_prompt_greets_with_lima_ai_info_and_marks_the_session(tmp_path):
    output = prompt_session(tmp_path, "echo greeted=$LIMA_AI_GREETED\nexit\n", info_script=True)
    assert output.count("GREETING") == 1
    assert "greeted=1" in output


def test_lima_ai_prompt_greets_before_the_first_prompt(tmp_path):
    output = prompt_session(tmp_path, "exit\n", info_script=True)
    assert output.index("GREETING") < output.index("l-ai")


def test_lima_ai_prompt_stays_quiet_in_a_shell_that_was_greeted_already(tmp_path):
    output = prompt_session(tmp_path, "exit\n", info_script=True, env_extra={"LIMA_AI_GREETED": "1"})
    assert "GREETING" not in output


def test_lima_ai_prompt_stays_quiet_when_lima_ai_info_is_missing(tmp_path):
    output = prompt_session(tmp_path, "exit\n")
    assert "lima-ai-info" not in output
    assert "No such file" not in output


def test_prompt_install_script_adds_one_bashrc_line_however_often_it_runs(tmp_path):
    from lima_ai.instance import PROMPT_INSTALL_SCRIPT

    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("PS1='stock> '\n")
    for _ in range(2):
        subprocess.run(
            ["bash", "-c", PROMPT_INSTALL_SCRIPT],
            input="# prompt\n",
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            check=True,
            text=True,
        )
    assert (home / ".config/lima-ai/prompt.sh").read_text() == "# prompt\n"
    bashrc = (home / ".bashrc").read_text()
    assert bashrc.startswith("PS1='stock> '\n")
    assert bashrc.count("# lima-ai prompt\n") == 1
    assert bashrc.count(". ~/.config/lima-ai/prompt.sh") == 1


def test_hook_starter_is_valid_bash_that_does_nothing_unmodified(tmp_path):
    starter = render_hook_starter()
    assert f"lima-ai {__version__}" in starter
    path = tmp_path / "starter.sh"
    path.write_text(starter)
    subprocess.run(["bash", "-n", path], check=True)
    result = subprocess.run(["bash", path], capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout == ""
    for needle in (
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        "# apt-get install -y openjdk-21-jdk-headless",
        'sudo -u "$SUDO_USER" -i bash -c',
        "sha256sum -c",
        "# java -version",
        "limactl shell dev-base",
        "~/.lima/dev-base/",
        "lima-ai config --edit",
        "lima-ai base --rebuild",
    ):
        assert needle in starter
