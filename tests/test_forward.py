import os
import signal
import socket
import threading
import time
from pathlib import Path

import click
import pytest

from lima_ai.forward import PortForward, ending_on_signals, port_in_use, split_args, ssh_argv
from lima_ai.runner import Runner


def test_ports_alone_leave_the_vm_to_be_picked():
    assert split_args(("3000", "8080:5173")) == (None, None, [PortForward(3000, 3000), PortForward(8080, 5173)])


def test_names_come_first_then_ports():
    assert split_args(("preludian/myapp", "feat-a", "3000", "3001:3000")) == (
        "preludian/myapp",
        "feat-a",
        [PortForward(3000, 3000), PortForward(3001, 3000)],
    )


def test_a_numeric_workspace_is_a_name_not_a_port():
    assert split_args(("preludian/myapp", "1234", "3000")) == ("preludian/myapp", "1234", [PortForward(3000, 3000)])


def test_a_project_path_with_a_space_is_a_name():
    assert split_args(("my app/site", "feat-a", "8080:3000")) == ("my app/site", "feat-a", [PortForward(8080, 3000)])


def test_no_arguments_leave_the_vm_to_be_picked_and_the_ports_to_be_asked():
    assert split_args(()) == (None, None, [])


def test_names_alone_leave_the_ports_to_be_asked():
    assert split_args(("preludian/myapp", "feat-a")) == ("preludian/myapp", "feat-a", [])


def test_two_arguments_that_are_not_both_ports_are_the_names_even_when_the_second_is_a_number():
    assert split_args(("preludian/myapp", "1234")) == ("preludian/myapp", "1234", [])


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("preludian/myapp",), "both PROJECT and WORKSPACE"),
        (("preludian/myapp", "feat-a", "web"), "'web' is not a port"),
        (("preludian/myapp", "feat-a", "3000:"), "'3000:' is not a port"),
        (("0",), "port 0 is out of range (1-65535)"),
        (("3000:65536",), "port 65536 is out of range (1-65535)"),
        (("3000", "3000:8000"), "Mac port 3000 is given twice"),
    ],
)
def test_bad_arguments_are_usage_errors(args, message):
    with pytest.raises(click.UsageError) as error:
        split_args(args)
    assert message in error.value.message


def test_ssh_argv_opens_its_own_connection_with_one_forward_per_port():
    config = Path("/Users/jon/.lima/dev-myapp-feat-a/ssh.config")
    assert ssh_argv(config, "dev-myapp-feat-a", [PortForward(3000, 3000), PortForward(8080, 5173)]) == [
        "ssh", "-F", str(config), "-N", "-a",
        "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes",
        "-o", "GatewayPorts=no",
        "-L", "3000:localhost:3000", "-L", "8080:localhost:5173",
        "lima-dev-myapp-feat-a",
    ]  # fmt: skip


def listening(family, address):
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.bind((address, 0))
    sock.listen()
    return sock


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_port_in_use_sees_an_ipv4_listener(address):
    with listening(socket.AF_INET, address) as sock:
        assert port_in_use(sock.getsockname()[1])


def test_port_in_use_sees_a_listener_on_ipv6_loopback_only():
    try:
        sock = listening(socket.AF_INET6, "::1")
    except OSError:
        pytest.skip("no IPv6 loopback on this machine")
    with sock:
        assert port_in_use(sock.getsockname()[1])


def test_port_is_free_again_right_after_its_listener_stops():
    """A forward stopped a moment ago, with a browser connection still open, must not count as taken."""
    sock = listening(socket.AF_INET, "127.0.0.1")
    port = sock.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    accepted, _ = sock.accept()
    accepted.close()
    sock.close()
    try:
        assert not port_in_use(port)
    finally:
        client.close()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
def test_a_signal_that_ends_lima_ai_ends_the_child_the_runner_waits_for(tmp_path, signum):
    pidfile = tmp_path / "pid"

    def refuse(signum, frame):
        raise AssertionError("the guard did not take over this signal")

    def kill_once_the_child_runs():
        while not (pidfile.exists() and pidfile.read_text().strip()):
            time.sleep(0.02)
        time.sleep(0.2)  # let the runner reach its wait: a signal before that would leave the child behind
        os.kill(os.getpid(), signum)

    before = signal.signal(signum, refuse)  # so a missing handler fails this test, not the whole run
    try:
        threading.Thread(target=kill_once_the_child_runs, daemon=True).start()
        with pytest.raises(SystemExit) as stop, ending_on_signals():
            Runner().run(["sh", "-c", f'echo $$ > "{pidfile}"; exec sleep 30'], interactive=True, check=False)
        assert stop.value.code == 128 + signum
        with pytest.raises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
        assert signal.getsignal(signum) is refuse
    finally:
        signal.signal(signum, before)


def test_a_signal_that_is_ignored_stays_ignored():
    """`nohup lima-ai port-forward` asks to survive a hangup; the guard must not undo that."""
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with ending_on_signals():
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)
