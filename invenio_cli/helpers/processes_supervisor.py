# SPDX-FileCopyrightText: 2026 CESNET a.l.e.
# SPDX-License-Identifier: MIT


"""
ProcessesSupervisor.

Features:
1) one child dies (or SIGINT/SIGTERM arrives) => all children are being terminated
2) formatted STDOUT and STDERR from children

NOTE: children must be started with
    Popen(..., stdout=PIPE, stderr=PIPE, start_new_session=True)
so each one gets its own process group (we kill whole groups).
"""

from __future__ import annotations

import os
import select
import signal
import time
from contextlib import contextmanager
from subprocess import Popen, TimeoutExpired
from types import TracebackType
from typing import Any, Callable, Final

from rich import box
from rich.console import Console, RenderableType
from rich.table import Table
from rich.text import Text

MAX_READ_SIZE: Final[int] = 2**16


# --- helpers ---------------------------------------------------------------
def raise_collected(errors: list[Exception], message: str) -> None:
    """Raise a single error as is, several errors as one exception."""
    if not errors:
        return
    if len(errors) == 1:
        raise errors[0]
    details = ", ".join(repr(error) for error in errors)
    raise RuntimeError(f"{message}: {details}") from errors[0]


class FormattedPrinter:
    """Format the supervisor's output and pass it to echo."""

    def __init__(self, echo: Callable[[str], None]) -> None:
        """Constructor."""
        self._console = Console()
        self._echo = echo
        self._name_column_width: int = 0

    @property
    def name_column_width(self) -> int:
        """Width of the process name column."""
        return self._name_column_width

    @name_column_width.setter
    def name_column_width(self, column_width: int) -> None:
        self._name_column_width = column_width

    def _render(self, renderable: RenderableType, **kwargs) -> str:
        """Render a rich object to a string (ANSI codes if the terminal supports it)."""
        with self._console.capture() as capture:
            self._console.print(renderable, **kwargs)
        return capture.get().rstrip("\n")

    def print_line(self, name: str, line: bytes, is_err: bool) -> None:
        """Print one output line prefixed with the process name."""
        text = line.decode(errors="replace").rstrip("\r")  # CRLF -> LF
        row = Text(f"{name.ljust(self.name_column_width)} │ ")
        row.append(text, style="red" if is_err else None)
        self._echo(self._render(row, soft_wrap=True))

    def print_start_banner(self, processes: list[SupervisedProcess]) -> None:
        """Print a table of the supervised processes."""
        table = Table(title="ProcessesSupervisor", title_justify="left", box=box.SQUARE)
        table.add_column("Process")
        table.add_column("PID")
        for process in processes:
            table.add_row(process.name, str(process.pid))
        for line in self._render(table).splitlines():
            self._echo(line)

    def print_end_banner(self, processes: list[SupervisedProcess]) -> None:
        """Print the return codes of the processes."""
        table = Table(
            title="ProcessesSupervisor: results", title_justify="left", box=box.SQUARE
        )
        table.add_column("Process")
        table.add_column("PID")
        table.add_column("Return code")
        for process in processes:
            table.add_row(
                process.name,
                str(process.pid),
                self._describe_returncode(process.returncode),
            )
        for line in self._render(table).splitlines():
            self._echo(line)

        if all(p.returncode is not None for p in processes):
            self._echo("✔ ProcessesSupervisor: all subprocesses terminated")
        else:
            self._echo("✗ ProcessesSupervisor: some subprocesses are still running")

    @staticmethod
    def _describe_returncode(returncode: int | None) -> str:
        if returncode is None:
            return "still running"
        if returncode < 0:  # killed by a signal
            try:
                return f"{returncode} ({signal.Signals(-returncode).name})"
            except ValueError:
                return str(returncode)
        return str(returncode)


class Pipe:
    """Self-pipe used to wake the poll loop from a signal handler."""

    def __init__(self) -> None:
        """Open a non-blocking pipe."""
        # init the file descriptors
        self.read_fd: int = -1
        self.write_fd: int = -1

        # open the pipe
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        os.set_blocking(self.write_fd, False)

    def close(self) -> None:
        """Close both ends of the pipe, safe to call repeatedly."""
        if self.write_fd != -1:
            os.close(self.write_fd)
            self.write_fd = -1

        if self.read_fd != -1:
            self._drain()  # possibly read remaining bytes
            os.close(self.read_fd)
            self.read_fd = -1

    def write(self, data: bytes) -> None:
        """Write data, ignored if the pipe is closed or full."""
        if self.write_fd == -1:
            return

        try:
            os.write(self.write_fd, data)

        except BlockingIOError:
            pass  # writing to the full pipe

    def read(self, size: int) -> bytes:
        """Read up to size bytes, empty if there is nothing to read."""
        if self.read_fd == -1:
            return b""

        try:
            return os.read(self.read_fd, size)

        except BlockingIOError:
            return b""  # reading from the empty pipe

    def _drain(self) -> None:
        self.read(MAX_READ_SIZE)

    def __enter__(self) -> Pipe:
        """Enter the context."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the pipe when leaving the context."""
        self.close()


class LineBuffer:
    """Accumulates raw bytes and yields only complete lines."""

    def __init__(self) -> None:
        """Constructor."""
        self._rest: bytes = b""
        self._max_line_size: int = 100

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add a chunk and return the lines completed by it."""
        # form lines by \n separator byte
        *lines, self._rest = (self._rest + chunk).split(b"\n")

        # do not exceed maximum _rest length
        while len(self._rest) > self._max_line_size:
            lines.append(self._rest[: self._max_line_size])
            self._rest = self._rest[self._max_line_size :]

        return lines

    def flush(self) -> list[bytes]:
        """Return the unterminated tail (on EOF)."""
        rest, self._rest = self._rest, b""
        return [rest] if rest else []


class Stream:
    """One output pipe (stdout or stderr) of a child. Autonomous: prints its own lines."""

    def __init__(
        self, name: str, fd: int, is_err: bool, printer: FormattedPrinter
    ) -> None:
        """Constructor."""
        self.name = name
        self.fd = fd
        self.is_err = is_err
        self._buffer = LineBuffer()
        self._printer = printer

    def _print(self, lines: list[bytes]) -> None:
        for line in lines:
            self._printer.print_line(self.name, line, self.is_err)

    def feed(self, chunk: bytes) -> None:
        """Print the lines completed by the chunk."""
        self._print(self._buffer.feed(chunk))

    def flush(self) -> None:
        """Print the unterminated tail (on EOF)."""
        self._print(self._buffer.flush())


class SupervisedProcess:
    """A child process under supervision."""

    def __init__(self, process: Popen, name: str) -> None:
        """Constructor."""
        self.process = process
        self.name = name
        self.pid: int = process.pid
        self.stdout_fd: int = -1
        self.stderr_fd: int = -1
        self.is_owning_group: bool = False

    def validate(self) -> None:
        """Check that the child was started as the supervisor requires."""
        process, name = self.process, self.name
        if process.poll() is not None:
            raise ValueError(f"{name}: process is no longer running")
        if process.stdout is None or process.stderr is None:
            raise ValueError(f"{name}: Popen must use stdout=PIPE and stderr=PIPE")
        if (
            os.getpgid(self.pid) != self.pid
        ):  # if this child is not the owner of the child's group
            raise ValueError(f"{name}: Popen must use start_new_session=True")

        self.stdout_fd = process.stdout.fileno()
        self.stderr_fd = process.stderr.fileno()
        self.is_owning_group = True

    def is_alive(self) -> bool:
        """Tell whether the child is still running."""
        return self.process.poll() is None

    def kill(self, force: bool = False) -> None:
        """Send SIGTERM, or SIGKILL if forced."""
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            if self.is_owning_group:
                os.killpg(self.pid, sig)  # kill the whole child's group
            elif self.is_alive():
                os.kill(
                    self.pid, sig
                )  # kill the child itself, but only if the child is still alive
        except (ProcessLookupError, PermissionError):
            pass

    def reap(self, timeout: float = 2.0) -> bool:
        """Collect the exit status & release sources. Returns False if the process is still alive."""
        try:
            self.process.wait(timeout=timeout)
            return True
        except TimeoutExpired:
            return False

    def close_fds(self) -> None:
        """Close the child's stdout and stderr pipes."""
        errors: list[Exception] = []
        for f in (self.process.stdout, self.process.stderr):
            if f is not None and not f.closed:
                try:
                    f.close()
                except Exception as e:
                    errors.append(e)  # need to still try the other pipe
        raise_collected(errors, "close failed")

    @property
    def returncode(self) -> int | None:
        """Return code, None while still running."""
        return self.process.poll()  # None while still running


# ---------------------------------------------------------------------------
class ProcessesSupervisor:
    """Supervise child processes and terminate them together."""

    GRACE_PERIOD: Final[float] = 10.0
    _SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGCHLD)

    def __init__(self, echo: Callable[[str], None]):
        """Constructor."""
        self._echo: Callable[[str], None] = echo
        self._printer: FormattedPrinter = FormattedPrinter(self._echo)
        self._activation_pipe: Pipe | None = None
        self._processes: list[SupervisedProcess] = []
        self._streams: dict[int, Stream] = {}
        self._old_handlers: dict[int, Any] = {}
        self._terminating: bool = False
        self._poller: select.poll | None = None

    # --- setup -------------------------------------------------------------
    def _register_processes(self, processes: list[tuple[str, Popen]]) -> None:
        # wrap everything first: cannot fail, so every child is now killable
        self._processes = [
            SupervisedProcess(process, name) for name, process in processes
        ]

        # validate + register streams; failures are collected and raised
        errors: list[Exception] = []
        for supervised_process in self._processes:
            try:
                supervised_process.validate()
                for fd, is_err in (
                    (supervised_process.stdout_fd, False),
                    (supervised_process.stderr_fd, True),
                ):
                    self._poller.register(fd, select.POLLIN | select.POLLHUP)
                    self._streams[fd] = Stream(
                        supervised_process.name, fd, is_err, self._printer
                    )
            except Exception as e:
                errors.append(e)

        self._raise_collected(errors)

    def _register_activation_pipe(self) -> None:
        self._poller.register(self._activation_pipe.read_fd, select.POLLIN)

    def _set_signal_handlers(self) -> None:
        for sig in self._SIGNALS:
            self._old_handlers[sig] = signal.signal(sig, self._signal_handler)

    def _restore_signal_handlers(self) -> None:
        for sig, handler in self._old_handlers.items():
            signal.signal(sig, handler if handler is not None else signal.SIG_DFL)

        self._old_handlers.clear()

    def _signal_handler(self, sig, _) -> None:
        """Callback when signal is received."""
        if not self._terminating:
            self._terminating = True  # block further possible activating
            self._activation_pipe.write(b"1")  # wake the poll loop

    @contextmanager
    def _signal_handlers(self):
        try:
            self._set_signal_handlers()
            yield
        finally:
            self._restore_signal_handlers()

    # --- helpers ------------------------------------------------------------
    def _raise_collected(self, errors: list[Exception]) -> None:
        """Raise the errors collected during a supervisor step."""
        raise_collected(errors, "ProcessesSupervisor: multiple errors")

    def _close_fds(self) -> None:  # ProcessesSupervisor
        errors: list[Exception] = []
        for process in self._processes:
            try:
                process.close_fds()
            except Exception as e:
                errors.append(e)

        self._raise_collected(errors)

    def _final_clean(self) -> None:
        try:
            self._close_fds()
        finally:
            self._terminating = False
            self._streams.clear()
            self._processes = []

    # --- output handling ---------------------------------------------------
    def _read_fd(self, fd: int) -> None:
        stream = self._streams[fd]
        chunk = os.read(fd, MAX_READ_SIZE)  # won't block, poll said it's readable
        if not chunk:  # EOF: the child closed its end
            stream.flush()
            self._poller.unregister(fd)
            del self._streams[fd]
            return
        stream.feed(chunk)

    def _poll(self, timeout_ms: int | None) -> None:
        """Wait up to timeout_ms for events; forward child output, consume the activation pipe if it fired."""
        for fd, _event in self._poller.poll(timeout_ms):
            if fd == self._activation_pipe.read_fd:
                self._poller.unregister(self._activation_pipe.read_fd)
            else:
                self._read_fd(fd)

    def _drain_remaining(self, timeout: float = 2.0) -> None:
        # clean the kernel buffers after dead children's writes
        deadline = time.monotonic() + timeout
        while self._streams and time.monotonic() < deadline:
            self._poll(100)

    def _wait_for_activation_signal(self) -> None:
        # forward STDOUT & STDERR until the activation signal fires
        while not self._terminating:
            self._poll(None)

    # --- termination -------------------------------------------------------
    def _kill_all_children(self, forcefully: bool = False) -> None:
        errors: list[Exception] = []
        for process in self._processes:
            try:
                process.kill(force=forcefully)
            except Exception as e:
                errors.append(e)

        self._raise_collected(errors)

    def _reap_all_zombies(self) -> None:
        errors: list[Exception] = []
        for process in self._processes:
            try:
                if not process.reap():
                    self._echo(f"  ✗ process {process.name} did not exit")
            except Exception as e:
                errors.append(e)

        self._raise_collected(errors)

    def _wait_for_termination(self) -> None:
        deadline = time.monotonic() + self.GRACE_PERIOD
        while time.monotonic() < deadline:
            if not any(p.is_alive() for p in self._processes):
                break
            self._poll(100)  # keep forwarding output while they shut down

    def _terminate_processes(self) -> None:
        self._terminating = True
        self._echo("\n⚠ ProcessesSupervisor: terminating all subprocesses...")

        errors: list[Exception] = []
        steps = (
            self._kill_all_children,  # gracefully kill children
            self._wait_for_termination,  # wait for children termination
            lambda: self._kill_all_children(
                forcefully=True
            ),  # kill all still alive children forcefully
            self._reap_all_zombies,  # clean subprocesses resources
            self._drain_remaining,  # clean kernel pipes
        )
        for step in steps:
            try:
                step()
            except Exception as e:
                errors.append(e)

        self._raise_collected(errors)

    # --- public ------------------------------------------------------------
    def supervise(self, processes: list[tuple[str, Popen]]) -> None:
        """Forward output until a child exits or a signal arrives."""
        if not processes:
            raise ValueError("ProcessesSupervisor: No processes to supervise.")

        with Pipe() as self._activation_pipe, self._signal_handlers():
            try:

                # init poller
                self._poller = select.poll()

                # register everything
                self._register_processes(processes)
                self._register_activation_pipe()

                #  print start banner
                self._printer.name_column_width = max(
                    len(name) for name, _ in processes
                )
                self._printer.print_start_banner(self._processes)

                # supervise
                self._wait_for_activation_signal()
            finally:
                # clean
                try:
                    self._terminate_processes()
                finally:
                    # print end banner
                    self._printer.print_end_banner(self._processes)

                    self._final_clean()
