import pytest

from partslib.cli import PLANNED, build_parser, main


def test_cli_exposes_the_commands_in_the_spec():
    subparsers = build_parser()._subparsers._group_actions[0].choices
    assert set(subparsers) == {"check", "build", "install", "add", "scan", "migrate", "verify", "vendor", "serve"}


@pytest.mark.parametrize("command", PLANNED or ["unused"])
def test_unimplemented_commands_fail_rather_than_pretend_to_succeed(command, capsys):
    if not PLANNED:
        pytest.skip("every command in the spec is built")
    assert main([command]) == 1
    assert "not implemented" in capsys.readouterr().err


def test_unknown_command_is_rejected():
    with pytest.raises(SystemExit) as excinfo:
        main(["nonsense"])
    assert excinfo.value.code == 2


def test_serve_exits_when_its_parent_closes_standard_input(tmp_path):
    """The macOS app (spec D8) relies on this: the server never outlives the app."""
    import socket
    import subprocess
    import sys

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "partslib", "--root", str(tmp_path), "serve", "--port", str(port), "--exit-with-parent"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            server.wait(timeout=1)  # still running while the pipe is open
        server.stdin.close()
        assert server.wait(timeout=10) is not None
    finally:
        server.kill()
