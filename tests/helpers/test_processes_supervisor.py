# SPDX-FileCopyrightText: 2026 CESNET a.l.e.
# SPDX-License-Identifier: MIT

"""Module helpers/processes_supervisor.py's tests."""

import os
import re
import signal
import sys
from subprocess import PIPE, Popen, TimeoutExpired
from unittest.mock import MagicMock, Mock, patch

import pytest

from invenio_cli.helpers.processes_supervisor import (
    FormattedPrinter,
    LineBuffer,
    Pipe,
    ProcessesSupervisor,
    Stream,
    SupervisedProcess,
)

# Children give up on their own, so a broken supervisor cannot hang the tests.
SLEEP = "import time; time.sleep(30)"


def _plain(lines):
    """Join echoed lines, without ANSI color codes."""
    return re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(lines))


@pytest.fixture()
def spawn():
    """Start Python children the way the supervisor expects them."""
    processes = []

    def _spawn(script, **kwargs):
        options = {"stdout": PIPE, "stderr": PIPE, "start_new_session": True}
        options.update(kwargs)
        process = Popen([sys.executable, "-u", "-c", script], **options)
        processes.append(process)
        return process

    yield _spawn

    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()


#
# LineBuffer and Stream
#


def test_line_buffer_returns_only_complete_lines():
    """An unterminated tail is kept until its newline arrives."""
    buffer = LineBuffer()

    assert buffer.feed(b"one\ntw") == [b"one"]
    assert buffer.feed(b"o\nthree") == [b"two"]
    assert buffer.flush() == [b"three"]
    assert buffer.flush() == []


def test_line_buffer_splits_overlong_lines():
    """A line without newline cannot grow without bound."""
    buffer = LineBuffer()

    assert buffer.feed(b"x" * 250) == [b"x" * 100, b"x" * 100]
    assert buffer.flush() == [b"x" * 50]


def test_stream_prints_complete_lines_and_the_tail():
    """A stream forwards its lines with its name and error flag."""
    printer = Mock()
    stream = Stream("web", fd=7, is_err=True, printer=printer)

    stream.feed(b"first\nlast")
    printer.print_line.assert_called_once_with("web", b"first", True)

    stream.flush()
    printer.print_line.assert_called_with("web", b"last", True)


#
# FormattedPrinter
#


def test_print_line_pads_the_name_column():
    """Names are aligned and CRLF endings are stripped."""
    lines = []
    printer = FormattedPrinter(lines.append)
    printer.name_column_width = 6

    printer.print_line("web", b"hello [bold]\r", is_err=False)

    assert _plain(lines) == "web    │ hello [bold]"


def test_print_line_replaces_undecodable_bytes():
    """Invalid UTF-8 from a child does not crash the supervisor."""
    lines = []

    FormattedPrinter(lines.append).print_line("web", b"a\xffb", is_err=True)

    assert "a�b" in _plain(lines)


@pytest.mark.parametrize(
    "returncode, expected",
    [
        (None, "still running"),
        (0, "0"),
        (3, "3"),
        (-signal.SIGTERM, f"-{int(signal.SIGTERM)} (SIGTERM)"),
        (-999, "-999"),
    ],
)
def test_describe_returncode(returncode, expected):
    """Return codes are readable, including deaths by signal."""
    assert FormattedPrinter._describe_returncode(returncode) == expected


@pytest.mark.parametrize(
    "returncode, expected",
    [
        (0, "all subprocesses terminated"),
        (None, "some subprocesses are still running"),
    ],
)
def test_print_end_banner(returncode, expected):
    """The end banner tells whether every subprocess terminated."""
    lines = []
    process = Mock(pid=123, returncode=returncode)
    process.name = "web"

    FormattedPrinter(lines.append).print_end_banner([process])

    assert "123" in _plain(lines)
    assert expected in lines[-1]


#
# Pipe
#


def test_pipe_does_not_block_and_closes_once():
    """Reading an empty pipe returns nothing, a closed pipe is inert."""
    with Pipe() as pipe:
        assert pipe.read(10) == b""
        pipe.write(b"1")
        assert pipe.read(10) == b"1"

    assert (pipe.read_fd, pipe.write_fd) == (-1, -1)
    pipe.write(b"1")
    assert pipe.read(10) == b""
    pipe.close()


#
# SupervisedProcess
#


def test_validate_accepts_a_group_leader(spawn):
    """A piped child in its own session passes validation."""
    process = spawn(SLEEP)
    supervised = SupervisedProcess(process, "web")

    supervised.validate()

    assert supervised.is_owning_group
    assert supervised.stdout_fd == process.stdout.fileno()
    assert supervised.stderr_fd == process.stderr.fileno()


@pytest.mark.parametrize(
    "options, message",
    [
        ({"stdout": None}, "stdout=PIPE and stderr=PIPE"),
        ({"stderr": None}, "stdout=PIPE and stderr=PIPE"),
        ({"start_new_session": False}, "start_new_session=True"),
    ],
)
def test_validate_rejects_wrong_popen_options(spawn, options, message):
    """Children must be piped and lead their own process group."""
    supervised = SupervisedProcess(spawn(SLEEP, **options), "web")

    with pytest.raises(ValueError, match=message):
        supervised.validate()

    assert not supervised.is_owning_group


def test_validate_rejects_a_dead_process(spawn):
    """A child that already exited cannot be supervised."""
    process = spawn("pass")
    process.wait()

    with pytest.raises(ValueError, match="no longer running"):
        SupervisedProcess(process, "web").validate()


@pytest.mark.parametrize(
    "force, expected_signal", [(False, signal.SIGTERM), (True, signal.SIGKILL)]
)
@patch("invenio_cli.helpers.processes_supervisor.os.killpg")
def test_kill_signals_the_whole_group(p_killpg, force, expected_signal):
    """A validated child is killed together with its group."""
    supervised = SupervisedProcess(Mock(pid=123), "web")
    supervised.is_owning_group = True

    supervised.kill(force=force)

    p_killpg.assert_called_once_with(123, expected_signal)


@patch("invenio_cli.helpers.processes_supervisor.os.killpg")
@patch("invenio_cli.helpers.processes_supervisor.os.kill")
def test_kill_without_own_group_signals_only_a_live_child(p_kill, p_killpg):
    """Without its own group only the child itself may be signalled."""
    process = Mock(pid=123)
    supervised = SupervisedProcess(process, "web")

    process.poll.return_value = 0
    supervised.kill()
    p_kill.assert_not_called()
    p_killpg.assert_not_called()

    process.poll.return_value = None
    supervised.kill()
    p_kill.assert_called_once_with(123, signal.SIGTERM)
    p_killpg.assert_not_called()


@patch(
    "invenio_cli.helpers.processes_supervisor.os.killpg",
    side_effect=ProcessLookupError,
)
def test_kill_ignores_a_vanished_group(p_killpg):
    """Killing an already gone group is not an error."""
    supervised = SupervisedProcess(Mock(pid=123), "web")
    supervised.is_owning_group = True

    supervised.kill()

    p_killpg.assert_called_once()


def test_reap_reports_a_process_that_does_not_exit():
    """reap returns False instead of raising on timeout."""
    process = Mock(pid=123)
    supervised = SupervisedProcess(process, "web")

    assert supervised.reap()

    process.wait.side_effect = TimeoutExpired("web", 2.0)
    assert not supervised.reap()


def test_close_fds_closes_both_pipes_despite_an_error():
    """A failing stdout close does not leave stderr open."""
    process = MagicMock(pid=123)
    process.stdout.closed = False
    process.stderr.closed = False
    process.stdout.close.side_effect = OSError("boom")

    with pytest.raises(OSError, match="boom"):
        SupervisedProcess(process, "web").close_fds()

    process.stderr.close.assert_called_once()


#
# ProcessesSupervisor
#


def test_supervise_requires_processes():
    """An empty process list is an error."""
    with pytest.raises(ValueError, match="No processes"):
        ProcessesSupervisor(Mock()).supervise([])


def test_supervise_terminates_siblings_when_one_child_exits(spawn):
    """One child dies, the others are terminated and all output is shown."""
    lines = []
    sleeper = spawn(SLEEP)
    short = spawn(
        "import sys, time; time.sleep(0.5);"
        "print('to stdout'); sys.stderr.write('to stderr');"
        "sys.exit(3)"
    )

    ProcessesSupervisor(lines.append).supervise(
        [("sleeper", sleeper), ("short", short)]
    )

    assert short.returncode == 3
    assert sleeper.returncode == -signal.SIGTERM
    output = _plain(lines)
    assert "short   │ to stdout" in output
    assert "short   │ to stderr" in output
    assert "all subprocesses terminated" in output
    assert sleeper.stdout.closed and sleeper.stderr.closed


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_supervise_stops_on_signal_and_restores_handlers(spawn, sig):
    """SIGINT/SIGTERM stop the children and old handlers come back."""
    lines = []

    def echo(line):
        """Signal ourselves once the child is up."""
        lines.append(line)
        if "ready" in line:
            os.kill(os.getpid(), sig)

    handlers = [signal.getsignal(s) for s in ProcessesSupervisor._SIGNALS]
    child = spawn(f"print('ready'); {SLEEP}")

    ProcessesSupervisor(echo).supervise([("web", child)])

    assert child.returncode == -signal.SIGTERM
    assert [signal.getsignal(s) for s in ProcessesSupervisor._SIGNALS] == handlers


@patch.object(ProcessesSupervisor, "GRACE_PERIOD", 0.5)
def test_supervise_kills_a_child_that_ignores_sigterm(spawn):
    """After the grace period the child is killed forcefully."""

    def echo(line):
        """Interrupt once the child ignores SIGTERM."""
        if "ready" in line:
            os.kill(os.getpid(), signal.SIGINT)

    child = spawn(
        "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
        f"print('ready'); {SLEEP}"
    )

    ProcessesSupervisor(echo).supervise([("stubborn", child)])

    assert child.returncode == -signal.SIGKILL


def test_supervise_kills_all_children_when_registration_fails(spawn):
    """An invalid child is reported and nothing is left running."""
    valid = spawn(SLEEP)
    invalid = spawn(SLEEP, start_new_session=False)

    with pytest.raises(ValueError, match="start_new_session=True"):
        ProcessesSupervisor(Mock()).supervise([("valid", valid), ("invalid", invalid)])

    assert valid.returncode == -signal.SIGTERM
    assert invalid.returncode == -signal.SIGTERM


def test_raise_collected_combines_several_errors():
    """One error is raised as is, several as one RuntimeError."""
    supervisor = ProcessesSupervisor(Mock())
    supervisor._raise_collected([])

    with pytest.raises(KeyError):
        supervisor._raise_collected([KeyError()])

    errors = [KeyError("first"), ValueError("second")]
    with pytest.raises(RuntimeError) as excinfo:
        supervisor._raise_collected(errors)
    assert "KeyError('first'), ValueError('second')" in str(excinfo.value)
    assert excinfo.value.__cause__ is errors[0]
