import io

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from lima_ai import menu
from lima_ai.claude_config import HookChoice
from lima_ai.menu import VmRow

DOWN = "\x1b[B"
ENTER = "\r"
CTRL_C = "\x03"
SPACE = " "

ROWS = [
    VmRow("preludian/site", "adjustments", "Running"),
    VmRow("acme/shop", "redesign", "Stopped"),
    VmRow("preludian/myapp", "feat-a", "Running"),
    VmRow("preludian/myapp", "feat-b", "Running"),
]


def run_menu(keys: str, rows=ROWS):
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        return menu.choose_vm(rows, input=pipe, output=DummyOutput())


def test_choices_put_running_vms_first_in_aligned_columns_with_the_project_by_its_last_folder():
    titles = [c.title for c in menu.choices(ROWS)]
    assert titles == [
        "myapp  feat-a",
        "myapp  feat-b",
        "site   adjustments",
        "shop   redesign",
    ]


def test_choices_are_ordered_by_the_name_shown_not_by_the_folder_above_it():
    rows = [VmRow("acme/zebra", "w", "Running"), VmRow("zoo/alpha", "w", "Running")]
    assert [c.title for c in menu.choices(rows)] == ["alpha  w", "zebra  w"]
    assert [c.title for c in menu.destroy_choices(rows)] == ["alpha  w  Running", "zebra  w  Running"]


def test_a_choice_still_answers_with_the_whole_project_path():
    assert menu.choices(ROWS)[0].value == ("preludian/myapp", "feat-a")
    assert menu.destroy_choices(ROWS)[0].value == ("preludian/myapp", "feat-a")


def test_choices_disable_every_status_but_running():
    rows = [VmRow("a/x", "w", "Running"), VmRow("a/y", "w", "Stopped"), VmRow("a/z", "w", "Broken")]
    assert [c.disabled for c in menu.choices(rows)] == [None, "Stopped", "Broken"]


def test_enter_picks_the_first_running_vm():
    assert run_menu(ENTER) == ("preludian/myapp", "feat-a")


def test_down_then_enter_picks_the_second():
    assert run_menu(DOWN + ENTER) == ("preludian/myapp", "feat-b")


def test_the_cursor_skips_stopped_vms():
    rows = [VmRow("a/x", "w", "Running"), VmRow("a/y", "w", "Stopped"), VmRow("a/z", "w", "Running")]
    assert run_menu(DOWN + ENTER, rows) == ("a/z", "w")


def test_ctrl_c_cancels(capsys):
    assert run_menu(CTRL_C) is None
    assert "Lima-ai" in capsys.readouterr().out


DIM = "\x1b[0;2m"  # how prompt_toolkit switches to dim text: reset, then SGR 2


@pytest.mark.parametrize(
    ("running", "dimmed"),
    [(True, "- shop   redesign (Stopped)"), (False, "- myapp  feat-a (Running)")],
)
def test_the_menu_dims_the_vms_that_cannot_be_picked_and_only_those(running, dimmed):
    rows = [VmRow("preludian/myapp", "feat-a", "Running"), VmRow("acme/shop", "redesign", "Stopped")]
    drawn = io.StringIO()
    terminal = Vt100_Output(drawn, lambda: Size(rows=24, columns=80), term="xterm-256color")
    with create_pipe_input() as pipe:
        pipe.send_text(ENTER)
        menu.choose_vm(rows, running=running, input=pipe, output=terminal)
    assert DIM + dimmed in drawn.getvalue()
    assert drawn.getvalue().count(DIM) == 1


def run_checklist(keys: str, rows=ROWS):
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        return menu.choose_vms(rows, input=pipe, output=DummyOutput())


def test_destroy_choices_show_status_in_a_third_aligned_column():
    titles = [c.title for c in menu.destroy_choices(ROWS)]
    assert titles == [
        "myapp  feat-a       Running",
        "myapp  feat-b       Running",
        "site   adjustments  Running",
        "shop   redesign     Stopped",
    ]


def test_destroy_choices_disable_nothing():
    rows = [VmRow("a/x", "w", "Running"), VmRow("a/y", "w", "Stopped"), VmRow("a/z", "w", "Broken")]
    assert [c.disabled for c in menu.destroy_choices(rows)] == [None, None, None]


def test_checklist_enter_with_nothing_ticked_returns_empty():
    assert run_checklist(ENTER) == []


def test_checklist_space_ticks_the_first_vm():
    assert run_checklist(SPACE + ENTER) == [("preludian/myapp", "feat-a")]


def test_checklist_can_tick_a_stopped_vm():
    assert run_checklist(DOWN + DOWN + DOWN + SPACE + ENTER) == [("acme/shop", "redesign")]


def test_checklist_a_ticks_every_vm():
    assert run_checklist("a" + ENTER) == [
        ("preludian/myapp", "feat-a"),
        ("preludian/myapp", "feat-b"),
        ("preludian/site", "adjustments"),
        ("acme/shop", "redesign"),
    ]


def test_checklist_ctrl_c_cancels(capsys):
    assert run_checklist(CTRL_C) is None
    assert "Lima-ai" in capsys.readouterr().out


# --- the hook checklist --------------------------------------------------------------

HOOKS = [
    HookChoice(
        "/Users/jon/.claude-display/push-event.sh", ("SessionStart", "Stop"), (".claude-display/push-event.sh",)
    ),
    HookChoice("~/bin/n.sh --go", ("PreToolUse (Bash)",), ("bin/n.sh",)),
]


def run_hooks(keys: str, ticked=()):
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        return menu.choose_hooks(HOOKS, ticked, "/Users/jon", input=pipe, output=DummyOutput())


def test_hook_choices_show_the_command_with_a_tilde_then_its_events():
    first, second = menu.hook_choices(HOOKS, {"~/bin/n.sh --go"}, "/Users/jon")
    assert first.title == "~/.claude-display/push-event.sh  SessionStart, Stop"
    assert second.title == "~/bin/n.sh --go                  PreToolUse (Bash)"
    assert (first.value, first.checked, second.checked) == (HOOKS[0].command, False, True)


def test_hook_checklist_enter_with_nothing_ticked_returns_empty():
    assert run_hooks(ENTER) == []


def test_hook_checklist_space_ticks_the_first_and_keeps_saved_ticks():
    assert run_hooks(SPACE + ENTER, ticked={"~/bin/n.sh --go"}) == [HOOKS[0].command, "~/bin/n.sh --go"]


def test_hook_checklist_ctrl_c_cancels():
    assert run_hooks(CTRL_C) is None


# --- picking a stopped VM (lima-ai start) --------------------------------------------


def test_choices_for_stopped_vms_put_them_first_and_disable_the_running_ones():
    picks = menu.choices(ROWS, running=False)
    assert picks[0].title == "shop   redesign"
    assert [c.disabled for c in picks] == [None, "Running", "Running", "Running"]


def test_enter_picks_the_first_stopped_vm():
    with create_pipe_input() as pipe:
        pipe.send_text(ENTER)
        assert menu.choose_vm(ROWS, running=False, input=pipe, output=DummyOutput()) == ("acme/shop", "redesign")
