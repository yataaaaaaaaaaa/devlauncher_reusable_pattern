# devlauncher

`devlauncher` is a tiny reusable Python API for launching a local development app made of several processes, such as a Python backend, a web frontend, and an optional Electron shell.

It is designed for projects managed with `uv`: define your launcher in a small Python file, then run it with `uv run`.

## Install in a project

For a local checkout of this package:

```bash
uv add --editable path/to/devlauncher
```

Or, while developing the launcher itself:

```bash
uv sync
uv run python -m devlauncher
```

## Minimal API

A launcher is just a `LauncherApp` containing declarative services:

```python
from devlauncher import LauncherApp, http_ready, open_browser, repo_root, require, service

app = LauncherApp(
    name="my-app",
    root=repo_root(markers=["pyproject.toml", "frontend/package.json"]),
    defaults={
        "host": "127.0.0.1",
        "backend_port": 8000,
        "frontend_port": 5173,
    },
    services=(
        service(
            "backend",
            cmd=["uv", "run", "python", "-m", "my_app.server", "--host", "{host}", "--port", "{backend_port}"],
            cwd=".",
            requires=(
                require.tool("uv"),
                require.file("pyproject.toml"),
                require.port_free("{host}", "{backend_port}"),
            ),
            ready=http_ready("http://{host}:{backend_port}/health"),
        ),
        service(
            "frontend",
            cmd=["npm", "run", "dev", "--", "--host", "{host}", "--port", "{frontend_port}"],
            cwd="frontend",
            requires=(
                require.tool("npm"),
                require.file("frontend/package.json"),
                require.dir("frontend/node_modules", hint="Run: cd frontend && npm install"),
            ),
            ready=http_ready("http://{host}:{frontend_port}"),
            depends_on=("backend",),
        ),
    ),
    actions=(
        open_browser("http://{host}:{frontend_port}", flag="--web"),
    ),
)

if __name__ == "__main__":
    raise SystemExit(app.run())
```

Run it:

```bash
uv run python launcher.py
uv run python launcher.py --web
uv run python launcher.py --host 0.0.0.0 --backend-port 9000
uv run python launcher.py --only backend
uv run python launcher.py --skip frontend
```

## Service options

```python
service(
    name="backend",
    cmd=["uv", "run", "python", "-m", "my_app.server"],
    cwd=".",
    env={"APP_ENV": "dev"},
    requires=(require.tool("uv"), require.file("pyproject.toml")),
    ready=http_ready("http://{host}:{port}/health"),
    depends_on=(),
    optional=False,
    enabled_by_default=True,
)
```

Values inside command arguments, paths, environment values, URLs, and requirements can reference `defaults` with Python format placeholders such as `{host}` or `{port}`.

## Optional services

Optional services get generated CLI flags automatically.

```python
service(
    "electron",
    cmd=["npm", "run", "electron:start"],
    cwd="frontend",
    depends_on=("frontend",),
    optional=True,
    enabled_by_default=True,
)
```

This creates:

```bash
uv run python launcher.py --no-electron
```

If `enabled_by_default=False`, the generated flag is:

```bash
uv run python launcher.py --with-electron
```

## Shutdown hook

Use `http_post` when a backend needs an explicit shutdown call before processes are terminated:

```python
from devlauncher import http_post

app = LauncherApp(
    name="my-app",
    root=repo_root(markers=["pyproject.toml"]),
    services=(...),
    on_shutdown=(http_post("http://{host}:{port}/runtime/shutdown"),),
)
```

## What the reusable API handles

- dependency ordering with `depends_on`
- preflight checks for tools, files, directories, and free ports
- process start and cleanup
- Unix process-group termination
- Windows process-group creation
- HTTP readiness checks
- generated CLI flags from `defaults`
- optional service flags such as `--no-electron`
- prefixed child-process logs

Project-specific launchers should only declare services. They should not duplicate process lifecycle, readiness, cleanup, or CLI plumbing.
