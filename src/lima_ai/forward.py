"""The parts of `lima-ai port-forward` that need no VM: its arguments, the port question, the ssh
command line, the port check."""

import contextlib
import re
import signal
import socket
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import click

from lima_ai.sync import ssh_host

PORT_SHAPE = re.compile(r"\d+(?::\d+)?")
MAX_PORT = 65535
LOOPBACK = ("127.0.0.1", "::1")
DEFAULT_PORTS = "3000"  # what Enter answers the port question with
PORTS_HELP = """\
Which ports of {vm} should open on this Mac's localhost?
  3000        localhost:3000 here reaches port 3000 in the VM
  8080:3000   localhost:8080 here reaches port 3000 in the VM
  3000 8000   several at once, separated by spaces"""
# What ends lima-ai from outside: kill, a hangup, and quit (Ctrl-\\).
ENDING_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


@dataclass(frozen=True)
class PortForward:
    """A port on this Mac's localhost and the VM port it reaches."""

    mac: int
    vm: int


def looks_like_port(token: str) -> bool:
    """Whether token has the shape of a port argument: PORT or MAC:VM."""
    return PORT_SHAPE.fullmatch(token) is not None


def _port_forward(token: str) -> PortForward:
    numbers = [int(part) for part in token.split(":")]
    for number in numbers:
        if not 1 <= number <= MAX_PORT:
            raise click.UsageError(f"port {number} is out of range (1-{MAX_PORT})")
    return PortForward(numbers[0], numbers[-1])


def parse_ports(tokens: Sequence[str]) -> list[PortForward]:
    """The forwards that PORT and MAC:VM tokens ask for; anything else, or a Mac port twice, is a usage error."""
    ports: list[PortForward] = []
    for token in tokens:
        if not looks_like_port(token):
            raise click.UsageError(f"'{token}' is not a port; write PORT or MAC:VM, such as 3000 or 8080:3000")
        port = _port_forward(token)
        if any(port.mac == other.mac for other in ports):
            raise click.UsageError(f"Mac port {port.mac} is given twice")
        ports.append(port)
    return ports


def split_args(args: Sequence[str]) -> tuple[str | None, str | None, list[PortForward]]:
    """(project, workspace, ports) from `[PROJECT WORKSPACE] [PORT...]`.

    Ports alone, or nothing, leave both names None, for the VM to be picked. Anything else starts
    with the two names, whatever they look like: a workspace is often a ticket number. No ports
    means they are still to be asked for.
    """
    project = workspace = None
    tokens = list(args)
    if not all(looks_like_port(token) for token in tokens):
        if len(tokens) < 2:
            raise click.UsageError("give both PROJECT and WORKSPACE, or neither to pick from the running VMs")
        project, workspace, *tokens = tokens
    return project, workspace, parse_ports(tokens)


def ask_ports(vm: str) -> list[PortForward]:
    """Explain the notation, then ask which ports of vm to forward until the answer names some; Enter takes 3000."""
    click.echo(PORTS_HELP.format(vm=vm), err=True)
    while True:
        answer = click.prompt("Ports", default=DEFAULT_PORTS, err=True)
        try:
            ports = parse_ports(answer.split())
        except click.UsageError as error:
            click.echo(error.message, err=True)
            continue
        if ports:
            return ports


def ssh_argv(ssh_config: Path, instance: str, ports: Sequence[PortForward]) -> list[str]:
    """One ssh that only forwards, on a connection of its own.

    Lima's ssh config shares one long-lived master connection (ControlMaster auto, ControlPersist
    yes); a forward asked of it would stay open after this command ends. With no bind address and
    GatewayPorts=no, -L listens on this Mac's loopback only, whatever the config file says.
    """
    argv = ["ssh", "-F", str(ssh_config), "-N", "-a"]
    for option in ("ControlMaster=no", "ControlPath=none", "ExitOnForwardFailure=yes", "GatewayPorts=no"):
        argv += ["-o", option]
    for port in ports:
        argv += ["-L", f"{port.mac}:localhost:{port.vm}"]
    return [*argv, ssh_host(instance)]


def port_in_use(port: int) -> bool:
    """Whether something on this Mac already answers on localhost:port, over IPv4 or IPv6.

    It connects instead of binding. ssh can still bind 127.0.0.1 beside a server that listens on
    every interface or only on ::1, and localhost would then be split between that server and the
    VM. A plain bind also reports a forward stopped a moment ago as taken while its connections linger.
    """
    for address in LOOPBACK:
        try:
            socket.create_connection((address, port), timeout=0.5).close()
        except OSError:
            continue
        return True
    return False


@contextlib.contextmanager
def ending_on_signals() -> Iterator[None]:
    """While active, a signal that ends lima-ai raises SystemExit, so subprocess.run kills the child it waits for.

    Python's default is to die at once and leave the child (the ssh tunnel) running.
    """

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    # A signal the caller ignores stays ignored: `nohup lima-ai port-forward` is meant to survive a hangup.
    wanted = [signum for signum in ENDING_SIGNALS if signal.getsignal(signum) is not signal.SIG_IGN]
    previous = {signum: signal.signal(signum, stop) for signum in wanted}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
