from __future__ import annotations

from devlauncher import LauncherApp, http_post, http_ready, open_browser, repo_root, require, service

app = LauncherApp(
    name="local-vn-rp-app",
    root=repo_root(markers=["pyproject.toml", "package.json"]),
    defaults={
        "host": "127.0.0.1",
        "port": 17860,
        "app_root": ".local/app",
        "story_root": ".local/stories",
        "output_root": ".local/output",
    },
    services=(
        service(
            "backend",
            cmd=[
                "uv",
                "run",
                "python",
                "-m",
                "backend.app.simple_server",
                "--host",
                "{host}",
                "--port",
                "{port}",
            ],
            requires=(
                require.tool("uv", hint="Install uv, then run: uv sync"),
                require.file("pyproject.toml"),
                require.port_free("{host}", "{port}"),
            ),
            ready=http_ready("http://{host}:{port}/health", expect={200}, timeout=30),
        ),
        service(
            "frontend",
            cmd=[
                "npm",
                "run",
                "electron:start",
                "--",
                "--backend=http://{host}:{port}",
                "--backend-host={host}",
                "--backend-port={port}",
                "--app-root={app_root}",
                "--story-root={story_root}",
                "--output-root={output_root}",
            ],
            requires=(
                require.tool("npm", hint="Install Node.js/npm."),
                require.file("package.json"),
                require.dir("node_modules", hint="Run: npm install --no-audit --no-fund"),
            ),
            depends_on=("backend",),
            optional=True,
            enabled_by_default=True,
        ),
    ),
    actions=(
        open_browser("http://{host}:{port}", flag="--web"),
    ),
    on_shutdown=(
        http_post("http://{host}:{port}/runtime/shutdown"),
    ),
)


if __name__ == "__main__":
    raise SystemExit(app.run())
