"""Root CLI command group for AgentEval."""

from __future__ import annotations

import click

from agenteval import __version__


@click.group(help="AgentEval: Domain-agnostic agent evaluation and trajectory attribution CLI.")
@click.version_option(version=__version__, prog_name="agenteval")
def cli() -> None:
    """Root command group."""


if __name__ == "__main__":
    cli()
