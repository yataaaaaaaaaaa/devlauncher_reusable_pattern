from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from urllib import error as urlerror
from urllib import request as urlrequest

Value = str | int | float | bool
Context = dict[str, Value]


class LauncherError(RuntimeError):
    """User-facing launcher failure."""


@dataclass(frozen=True)
class RootResolver:
    """Resolve the project root before service paths are evaluated."""

    markers: tuple[str, ...]
    start: Path | None = None

    def resolve(self) -> Path:
        current = (self.start or Path.cwd()).resolve()
        for candidate in (current, *current.parents):
            if all((candidate / marker).exists() for marker in self.markers):
                return candidate
        marker_list = ", ".join(self.markers)
        raise LauncherError(f"Could not find project root containing: {marker_list}")


@dataclass(frozen=True)
class Requirement:
    kind: str
    value: str
    hint: str | None = None

    def check(self, root: Path, context: Context) -> None:
        value = _format(self.value, context)
        if self.kind == "tool":
            if shutil.which(value) is None:
                raise LauncherError(
                    _with_hint(
                        f"Required executable not found on PATH: {value}", self.hint
                    )
                )
            return
        if self.kind == "file":
            path = root / value
            if not path.is_file():
                raise LauncherError(
                    _with_hint(f"Required file does not exist: {path}", self.hint)
                )
            return
        if self.kind == "dir":
            path = root / value
            if not path.is_dir():
                raise LauncherError(
                    _with_hint(f"Required directory does not exist: {path}", self.hint)
                )
            return
        if self.kind == "port_free":
            host, port_text = value.rsplit(":", 1)
            port = int(port_text)
            if not _port_is_free(host, port):
                raise LauncherError(
                    _with_hint(f"Port is already in use: {host}:{port}", self.hint)
                )
            return
        raise LauncherError(f"Unknown requirement kind: {self.kind}")


class require:
    """Small namespace for preflight checks."""

    @staticmethod
    def tool(name: str, *, hint: str | None = None) -> Requirement:
        return Requirement("tool", name, hint)

    @staticmethod
    def file(path: str, *, hint: str | None = None) -> Requirement:
        return Requirement("file", path, hint)

    @staticmethod
    def dir(path: str, *, hint: str | None = None) -> Requirement:
        return Requirement("dir", path, hint)

    @staticmethod
    def port_free(
        host: str, port: str | int, *, hint: str | None = None
    ) -> Requirement:
        return Requirement("port_free", f"{host}:{port}", hint)


@dataclass(frozen=True)
class ReadyCheck:
    url: str
    expect: frozenset[int] = frozenset({200})
    timeout: float = 30.0
    interval: float = 0.25

    def wait(self, process: ManagedProcess, context: Context) -> None:
        url = _format(self.url, context)
        deadline = time.monotonic() + self.timeout
        last_error: str | None = None
        while time.monotonic() < deadline:
            exit_code = process.poll()
            if exit_code is not None:
                raise LauncherError(
                    f"{process.name} exited before becoming ready with code {exit_code}"
                )
            try:
                with urlrequest.urlopen(
                    url, timeout=min(1.0, self.interval + 0.25)
                ) as response:
                    if response.status in self.expect:
                        return
                    last_error = f"HTTP {response.status} from {url}"
            except (OSError, urlerror.URLError) as exc:
                last_error = str(exc)
            time.sleep(self.interval)
        detail = f" Last error: {last_error}" if last_error else ""
        raise LauncherError(
            f"{process.name} was not ready at {url} after {self.timeout:.1f}s.{detail}"
        )


@dataclass(frozen=True)
class Action:
    kind: str
    url: str
    flag: str | None = None
    timeout: float = 1.0

    def run(self, context: Context) -> None:
        url = _format(self.url, context)
        if self.kind == "open_browser":
            webbrowser.open(url)
            return
        if self.kind == "http_post":
            request = urlrequest.Request(
                url,
                data=b"{}",
                headers={"content-type": "application/json"},
                method="POST",
            )
            try:
                urlrequest.urlopen(request, timeout=self.timeout).close()
            except OSError:
                pass
            return
        raise LauncherError(f"Unknown action kind: {self.kind}")


@dataclass(frozen=True)
class Service:
    name: str
    cmd: tuple[str, ...]
    cwd: str = "."
    env: Mapping[str, str] = field(default_factory=dict)
    ready: ReadyCheck | None = None
    requires: tuple[Requirement, ...] = ()
    depends_on: tuple[str, ...] = ()
    optional: bool = False
    enabled_by_default: bool = True


@dataclass
class ManagedProcess:
    name: str
    process: subprocess.Popen[bytes]
    log_threads: list[threading.Thread] = field(default_factory=list)

    def poll(self) -> int | None:
        return self.process.poll()

    def terminate(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            if os.name == "nt":
                self.process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            return

    def kill(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            if os.name == "nt":
                self.process.kill()
            else:
                os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return


@dataclass(frozen=True)
class LauncherApp:
    name: str
    root: RootResolver
    services: tuple[Service, ...]
    defaults: Mapping[str, Value] = field(default_factory=dict)
    actions: tuple[Action, ...] = ()
    on_shutdown: tuple[Action, ...] = ()
    prefix_logs: bool = True
    kill_timeout: float = 5.0

    def cli(self) -> LauncherCli:
        return LauncherCli(self)

    def run(self, argv: Sequence[str] | None = None) -> int:
        return self.cli().run(argv)


class LauncherCli:
    def __init__(self, app: LauncherApp) -> None:
        self.app = app

    def run(self, argv: Sequence[str] | None = None) -> int:
        try:
            parsed = self._parse(argv)
            context = self._context(parsed)
            root = self.app.root.resolve()
            services = self._select_services(parsed)
            runner = LauncherRunner(self.app, root, context, services, parsed)
            return runner.run()
        except LauncherError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    def _parse(self, argv: Sequence[str] | None) -> argparse.Namespace:
        parser = argparse.ArgumentParser(description=f"Launch {self.app.name}")
        for key, value in self.app.defaults.items():
            option = "--" + key.replace("_", "-")
            if isinstance(value, bool):
                group = parser.add_mutually_exclusive_group()
                group.add_argument(option, dest=key, action="store_true", default=value)
                group.add_argument(
                    "--no-" + key.replace("_", "-"), dest=key, action="store_false"
                )
            else:
                parser.add_argument(option, default=value, type=type(value))
        parser.add_argument(
            "--only",
            action="append",
            default=[],
            metavar="SERVICE",
            help="Start only this service and its dependencies. Can be repeated.",
        )
        parser.add_argument(
            "--skip",
            action="append",
            default=[],
            metavar="SERVICE",
            help="Skip a service. Can be repeated.",
        )
        for svc in self.app.services:
            if svc.optional:
                safe_name = svc.name.replace("_", "-")
                if svc.enabled_by_default:
                    parser.add_argument(
                        f"--no-{safe_name}",
                        action="store_true",
                        dest=f"no_service_{svc.name}",
                        help=f"Do not start {svc.name}.",
                    )
                else:
                    parser.add_argument(
                        f"--with-{safe_name}",
                        action="store_true",
                        dest=f"with_service_{svc.name}",
                        help=f"Start {svc.name}.",
                    )
        for action in self.app.actions:
            if action.flag is not None:
                parser.add_argument(
                    action.flag,
                    action="store_true",
                    dest=_flag_dest(action.flag),
                    help=f"Run action: {action.kind}.",
                )
        return parser.parse_args(argv)

    def _context(self, parsed: argparse.Namespace) -> Context:
        context: Context = {}
        for key, value in self.app.defaults.items():
            parsed_value = getattr(parsed, key)
            if not isinstance(parsed_value, (str, int, float, bool)):
                parsed_value = value
            context[key] = parsed_value
        return context

    def _select_services(self, parsed: argparse.Namespace) -> tuple[Service, ...]:
        by_name = {service.name: service for service in self.app.services}
        unknown = sorted((set(parsed.only) | set(parsed.skip)) - set(by_name))
        if unknown:
            raise LauncherError(f"Unknown service(s): {', '.join(unknown)}")

        selected: set[str]
        if parsed.only:
            selected = set()
            for name in parsed.only:
                self._add_with_dependencies(name, by_name, selected)
        else:
            selected = {
                svc.name
                for svc in self.app.services
                if not svc.optional or svc.enabled_by_default
            }
            for svc in self.app.services:
                if svc.optional:
                    no_attr = f"no_service_{svc.name}"
                    with_attr = f"with_service_{svc.name}"
                    if getattr(parsed, no_attr, False):
                        selected.discard(svc.name)
                    if getattr(parsed, with_attr, False):
                        selected.add(svc.name)
            for name in list(selected):
                self._add_with_dependencies(name, by_name, selected)

        selected -= set(parsed.skip)
        for svc in self.app.services:
            if svc.name not in selected:
                continue
            missing_dependencies = [
                dep for dep in svc.depends_on if dep not in selected
            ]
            if missing_dependencies:
                raise LauncherError(
                    f"Cannot start {svc.name} without required dependency/dependencies: "
                    f"{', '.join(missing_dependencies)}"
                )
        ordered = _topological_order(self.app.services)
        return tuple(svc for svc in ordered if svc.name in selected)

    def _add_with_dependencies(
        self, name: str, by_name: Mapping[str, Service], selected: set[str]
    ) -> None:
        if name in selected:
            return
        service = by_name.get(name)
        if service is None:
            raise LauncherError(f"Unknown service: {name}")
        selected.add(name)
        for dependency in service.depends_on:
            self._add_with_dependencies(dependency, by_name, selected)


class LauncherRunner:
    def __init__(
        self,
        app: LauncherApp,
        root: Path,
        context: Context,
        services: tuple[Service, ...],
        parsed: argparse.Namespace,
    ) -> None:
        self.app = app
        self.root = root
        self.context = context
        self.services = services
        self.parsed = parsed
        self.children: list[ManagedProcess] = []
        self.shutting_down = False

    def run(self) -> int:
        self._validate()
        self._install_signal_handlers()
        try:
            for svc in self.services:
                managed = self._start(svc)
                self.children.append(managed)
                if svc.ready is not None:
                    svc.ready.wait(managed, self.context)
            self._run_start_actions()
            return self._monitor()
        except KeyboardInterrupt:
            return 130
        finally:
            self.stop()

    def _validate(self) -> None:
        for svc in self.services:
            if not svc.cmd:
                raise LauncherError(f"Service {svc.name} has an empty command.")
            for requirement in svc.requires:
                requirement.check(self.root, self.context)

    def _install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: object) -> None:
            self.stop()
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)

    def _start(self, svc: Service) -> ManagedProcess:
        cmd = tuple(_format(part, self.context) for part in svc.cmd)
        executable = _resolve_executable(cmd[0])
        full_cmd = (executable, *cmd[1:])
        cwd = self.root / _format(svc.cwd, self.context)
        if not cwd.is_dir():
            raise LauncherError(
                f"Working directory for {svc.name} does not exist: {cwd}"
            )
        env = os.environ.copy()
        env.update(
            {key: _format(value, self.context) for key, value in svc.env.items()}
        )
        print(f"starting {svc.name}: {' '.join(cmd)}", flush=True)
        popen_kwargs: dict[str, object] = {
            "cwd": str(cwd),
            "env": env,
            "stderr": subprocess.STDOUT,
        }
        if self.app.prefix_logs:
            popen_kwargs["stdout"] = subprocess.PIPE
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            popen_kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(full_cmd, **popen_kwargs)
        except OSError as exc:
            raise LauncherError(f"Could not start {svc.name}: {exc}") from exc
        managed = ManagedProcess(svc.name, process)
        if self.app.prefix_logs and process.stdout is not None:
            thread = threading.Thread(
                target=_pipe_logs, args=(svc.name, process.stdout), daemon=True
            )
            thread.start()
            managed.log_threads.append(thread)
        return managed

    def _run_start_actions(self) -> None:
        for action in self.app.actions:
            if action.flag is None or getattr(
                self.parsed, _flag_dest(action.flag), False
            ):
                action.run(self.context)

    def _monitor(self) -> int:
        if not self.children:
            print("No services selected.", flush=True)
            return 0
        while True:
            for child in self.children:
                exit_code = child.poll()
                if exit_code is not None:
                    print(f"{child.name} exited with code {exit_code}", flush=True)
                    return int(exit_code)
            time.sleep(0.25)

    def stop(self) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True

        # Phase 1: give app-level shutdown hooks a chance to unload models,
        # flush state, close DBs, etc.
        for action in self.app.on_shutdown:
            action.run(self.context)

        # Phase 2: ask each owned process to exit gracefully.
        for child in reversed(self.children):
            child.terminate()

        # Phase 3: wait a little for graceful exits.
        deadline = time.monotonic() + self.app.kill_timeout
        still_running: list[ManagedProcess] = []

        for child in reversed(self.children):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                child.process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                still_running.append(child)

        # Phase 4: force-kill anything still alive.
        for child in still_running:
            child.kill()

        # Optional: reap killed processes.
        for child in still_running:
            try:
                child.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def service(
    name: str,
    cmd: Sequence[str],
    *,
    cwd: str = ".",
    env: Mapping[str, str] | None = None,
    ready: ReadyCheck | None = None,
    requires: Sequence[Requirement] = (),
    depends_on: Sequence[str] = (),
    optional: bool = False,
    enabled_by_default: bool = True,
) -> Service:
    return Service(
        name=name,
        cmd=tuple(cmd),
        cwd=cwd,
        env=dict(env or {}),
        ready=ready,
        requires=tuple(requires),
        depends_on=tuple(depends_on),
        optional=optional,
        enabled_by_default=enabled_by_default,
    )


def http_ready(
    url: str,
    *,
    expect: set[int] | frozenset[int] = frozenset({200}),
    timeout: float = 30.0,
    interval: float = 0.25,
) -> ReadyCheck:
    return ReadyCheck(
        url=url, expect=frozenset(expect), timeout=timeout, interval=interval
    )


def open_browser(url: str, *, flag: str = "--web") -> Action:
    return Action(kind="open_browser", url=url, flag=flag)


def http_post(url: str, *, timeout: float = 1.0) -> Action:
    return Action(kind="http_post", url=url, timeout=timeout)


def repo_root(*, markers: Sequence[str], start: Path | None = None) -> RootResolver:
    return RootResolver(markers=tuple(markers), start=start)


def _format(value: str, context: Mapping[str, Value]) -> str:
    return value.format(**context)


def _with_hint(message: str, hint: str | None) -> str:
    return message if hint is None else f"{message}\nHint: {hint}"


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) != 0


def _resolve_executable(executable: str) -> str:
    if _is_explicit_path(executable):
        path = Path(executable)
        if path.exists():
            return str(path)
        raise LauncherError(f"Executable not found: {executable}")
    resolved = shutil.which(executable)
    if resolved is None:
        raise LauncherError(f"Executable not found on PATH: {executable}")
    return resolved


def _is_explicit_path(executable: str) -> bool:
    return any(separator in executable for separator in ("/", "\\")) or bool(
        Path(executable).drive
    )


def _pipe_logs(name: str, stream: object) -> None:
    for raw_line in iter(stream.readline, b""):
        try:
            line = raw_line.decode(errors="replace").rstrip()
        except AttributeError:
            line = str(raw_line).rstrip()
        if line:
            print(f"[{name}] {line}", flush=True)


def _flag_dest(flag: str) -> str:
    return "action_" + flag.lstrip("-").replace("-", "_")


def _topological_order(services: Sequence[Service]) -> tuple[Service, ...]:
    by_name = {svc.name: svc for svc in services}
    visiting: set[str] = set()
    visited: set[str] = set()
    ordered: list[Service] = []

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise LauncherError(f"Cycle in service dependencies around: {name}")
        svc = by_name.get(name)
        if svc is None:
            raise LauncherError(f"Unknown dependency: {name}")
        visiting.add(name)
        for dep in svc.depends_on:
            visit(dep)
        visiting.remove(name)
        visited.add(name)
        ordered.append(svc)

    for service_item in services:
        visit(service_item.name)
    return tuple(ordered)
