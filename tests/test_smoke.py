"""Baseline CLI smoke test."""

from click.testing import CliRunner

from agenteval import __version__
from agenteval.cli.main import cli


def test_cli_version() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output
