"""CLI tests: documented README options parse; no pretend server yet."""

from __future__ import annotations

import pytest

from polytoe.cli import build_parser, main


class TestParser:
    def test_help_lists_documented_options(self, capsys):
        with pytest.raises(SystemExit) as info:
            build_parser().parse_args(["--help"])
        assert info.value.code == 0
        text = capsys.readouterr().out
        for option in (
            "--host",
            "--port",
            "--admin-host",
            "--admin-port",
            "--data-dir",
        ):
            assert option in text
        assert "127.0.0.1" in text
        assert "8080" in text
        assert "8081" in text

    def test_readme_invocation_parses(self):
        args = build_parser().parse_args(
            [
                "--host",
                "127.0.0.1",
                "--port",
                "8080",
                "--admin-host",
                "127.0.0.1",
                "--admin-port",
                "8081",
                "--data-dir",
                "./experiment-1",
            ]
        )
        assert args.host == "127.0.0.1"
        assert args.port == 8080
        assert args.admin_host == "127.0.0.1"
        assert args.admin_port == 8081
        assert args.data_dir == "./experiment-1"

    def test_defaults(self):
        args = build_parser().parse_args(["--data-dir", "/tmp/polytoe-data"])
        assert args.host == "127.0.0.1"
        assert args.port == 8080
        assert args.admin_host == "127.0.0.1"
        assert args.admin_port == 8081

    def test_data_dir_required(self, capsys):
        with pytest.raises(SystemExit) as info:
            build_parser().parse_args([])
        assert info.value.code == 2
        assert "--data-dir" in capsys.readouterr().err

    def test_port_must_be_integer(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--data-dir", "d", "--port", "http"])


class TestMain:
    def test_reports_missing_server_and_exits_nonzero(self, capsys):
        assert main(["--data-dir", "./experiment-1"]) == 1
        err = capsys.readouterr().err
        assert "not implemented" in err
        assert "polytoe" in err
