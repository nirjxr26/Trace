"""Fast console-script entrypoint."""


def main() -> None:
    import sys

    if sys.argv[1:] == ["tui"]:
        from trace_core.tui.app import run_tui

        run_tui()
        return

    if sys.argv[1:] in (["--version"], ["-v"]):
        from trace_core import __version__

        print(f"Trace v{__version__}")
        return

    from trace_core.cli.main import app

    app()
