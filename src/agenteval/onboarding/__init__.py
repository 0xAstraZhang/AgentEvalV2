"""Bundled builder guide, external adapters and diagnostic verifier."""

from importlib.resources import files
from pathlib import Path
from typing import Literal

from .verifier import GateResult, VerificationIssue, VerificationReport, verify_adapter

__all__ = [
    "GateResult",
    "VerificationIssue",
    "VerificationReport",
    "copy_template",
    "get_onboarding_skill_text",
    "verify_adapter",
]


def get_onboarding_skill_text() -> str:
    return files(__package__).joinpath("AGENT_ONBOARDING_SKILL.md").read_text(encoding="utf-8")


def copy_template(template: Literal["A", "B", "C"], dest: Path) -> list[Path]:
    directories = {
        "A": "template_a_proxy",
        "B": "template_b_python_wrapper",
        "C": "template_c_http_adapter",
    }
    if template not in directories:
        raise ValueError("Choose template A, B or C")
    source = files(__package__).joinpath("templates", directories[template], "adapter.py")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "adapter.py"
    with target.open("xb") as out:
        out.write(source.read_bytes())
    return [target]
