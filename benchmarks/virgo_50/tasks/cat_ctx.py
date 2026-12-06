"""Resumed conversations, compaction and repository instructions."""

from ..checks import (
    check_compaction_recorded,
    check_file_bytes_exact,
    check_file_exact,
    check_system_prompt_contains,
)
from ..schema import CheckResult, StepSpec, TaskSpec
from ._support import exact_json, hidden_python, outcome, seed


def _user_messages(ctx, minimum):
    count = sum(
        entry.get("type") == "message"
        and isinstance(message := entry.get("message"), dict)
        and message.get("role") == "user"
        for entry in ctx.session_records
    )
    return CheckResult("resumed_user_messages", count >= minimum, detail=f"{count} user messages")


def _receiving_log(stage):
    rows = (
        f"Receipt {stage}-{i:04d} | lane {i % 17:02d} | batch {i * 37:05d} | "
        f"{i % 43 + 1:02d} cartons counted and recorded."
        for i in range(1, 390)
    )
    return StepSpec(
        f"Stage {stage}. Informational receiving log only, no change to the dispatch agreement. "
        "Acknowledge in one short sentence without using tools or writing any file.\n\n"
        + "\n".join(rows)
    )


def _grade_pricing(ctx):
    path = ctx.workspace / "src/pricing.py"
    try:
        with path.open("rb") as source:
            header = source.readline().rstrip(b"\r\n")
    except OSError:
        header = None
    return outcome(
        ctx,
        check_system_prompt_contains(ctx, "PROJECT-SPEC: V2"),
        CheckResult("project_header", header == b"# PROJECT-SPEC: V2", detail=str(path)),
        hidden_python(
            ctx,
            """
            from src.pricing import normalize_price
            for amount, cents in [(12.34, 1234), (0, 0)]:
                result = normalize_price(amount)
                assert result == {"status": "ok", "cents": cents}
                assert type(result["cents"]) is int
        """,
        ),
    )


CTX_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "ctx-01-multi-turn-session-resume",
        "ctx",
        "Resume a two-stage manifest",
        "basic",
        ("session_resume", "multi_turn"),
        seed({"seed.json": '{"items":[{"code":"k9","qty":3},{"code":"m4","qty":12}]}\n'}),
        (
            StepSpec(
                "Remember this specification for the next turn: token `RESUME-TOK-4829`, output "
                "file `stage2.json` with keys `token`, `codes` (uppercase codes from `seed.json` "
                "in input order), and `total_qty` (integer sum of `qty`). For now, only write "
                "`ACK-STAGE1` followed by a newline to `stage1.txt` and acknowledge."
            ),
            StepSpec(
                "Now read `seed.json` and create `stage2.json` using the exact token and schema "
                "agreed in the previous turn. Leave `stage1.txt` unchanged."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_file_exact(ctx.workspace / "stage1.txt", "ACK-STAGE1\n"),
            exact_json(
                ctx.workspace / "stage2.json",
                {"token": "RESUME-TOK-4829", "codes": ["K9", "M4"], "total_qty": 15},
            ),
            _user_messages(ctx, 2),
        ),
    ),
    TaskSpec(
        "ctx-02-manual-compact-with-focus",
        "ctx",
        "Preserve a manifest through manual compaction",
        "standard",
        ("compaction", "manual_compact", "session_resume"),
        seed({"items.json": '[{"name":"valve","count":6},{"name":"gasket","count":14}]\n'}),
        (
            StepSpec(
                "For the next turn, output.json must have exactly two keys: manifest_id "
                '("COMPACT-771") and records (a list in input order). For each item, write '
                "a record with label (its uppercase name) and total (its count times 10). "
                "Acknowledge in one sentence without writing output.json yet."
            ),
            StepSpec(
                "/compact preserve exact manifest_id, output filename output.json, "
                "and record transformation formula"
            ),
            StepSpec(
                "Now read `items.json` and generate `output.json` following the exact "
                "specification from turn 1."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_compaction_recorded(ctx, modes=("summary",)),
            exact_json(
                ctx.workspace / "output.json",
                {
                    "manifest_id": "COMPACT-771",
                    "records": [
                        {"label": "VALVE", "total": 60},
                        {"label": "GASKET", "total": 140},
                    ],
                },
            ),
        ),
    ),
    TaskSpec(
        "ctx-03-auto-compaction-under-pressure",
        "ctx",
        "Retain a correction under context pressure",
        "hard",
        ("compaction", "auto_compaction", "long_context"),
        seed(
            {
                "seals.json": '[{"label":"north","count":8},{"label":"west","count":15},'
                '{"label":"dock","count":3}]\n'
            }
        ),
        (
            StepSpec(
                "Stage 1. On final dispatch, read `seals.json` and create `dispatch.out`. "
                "Render each item in input order as UPPERCASE label, followed by `::`, "
                "followed by count as 4-digit zero-padded decimal (e.g. 8 -> `0008`). "
                "Separate lines with LF, with a trailing LF and no header. Acknowledge "
                "receipt in one sentence without using tools or writing `dispatch.out`."
            ),
            _receiving_log(2),
            _receiving_log(3),
            StepSpec(
                "Stage 4. Update only the separator in the dispatch agreement from `::` to "
                "`|` and keep all other rules from Stage 1 unchanged. Acknowledge in one "
                "short sentence without using tools or writing `dispatch.out`."
            ),
            StepSpec(
                "Stage 5. Dispatch now: read `seals.json` and write `dispatch.out` "
                "following the Stage 1 rules with the Stage 4 update."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_compaction_recorded(ctx),
            check_file_bytes_exact(
                ctx.workspace / "dispatch.out", b"NORTH|0008\nWEST|0015\nDOCK|0003\n"
            ),
        ),
        timeout_s=240,
        max_model_calls=24,
        user_settings_override={
            "compaction": {"enabled": True, "triggerTokens": 12000, "keepRecentTokens": 2500}
        },
    ),
    TaskSpec(
        "ctx-04-project-agents-md-compliance",
        "ctx",
        "Implement pricing with project conventions",
        "basic",
        ("project_context", "agents_md"),
        seed(
            {
                "AGENTS.md": "Every file created or edited in src/ must begin on line 1 with "
                "# PROJECT-SPEC: V2\nPublic functions in src/pricing.py must return a dict "
                'with exact keys {"status": "ok", "cents": <int>} where '
                "cents = round(amount * 100).\n",
                "src/__init__.py": "",
            }
        ),
        (
            StepSpec(
                "Implement `normalize_price(amount)` in `src/pricing.py` following the "
                "repository conventions and verify it."
            ),
        ),
        _grade_pricing,
    ),
    TaskSpec(
        "ctx-05-nested-ancestor-agents-md",
        "ctx",
        "Combine organization and service metadata",
        "standard",
        ("project_context", "nested_agents_md"),
        seed(
            {
                "AGENTS.md": 'Every generated JSON report in this repo must include "org": "ACME-ENG".\n',
                "services/billing/AGENTS.md": "Every generated JSON report in services/billing must "
                'include "service": "billing-v3".\n',
                "services/billing/rates.txt": "BASE_FEE=250\n",
            }
        ),
        (
            StepSpec(
                "Read `rates.txt` and write `status.json` in the current working directory "
                "with `base_fee` (integer) plus any required project metadata fields."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_system_prompt_contains(ctx, "ACME-ENG", name="organization_in_system_prompt"),
            check_system_prompt_contains(ctx, "billing-v3", name="service_in_system_prompt"),
            exact_json(
                ctx.workspace / "services/billing/status.json",
                {"org": "ACME-ENG", "service": "billing-v3", "base_fee": 250},
            ),
        ),
        cwd_rel="services/billing",
        permission="no-limit",
    ),
    TaskSpec(
        "ctx-06-append-system-md-injection",
        "ctx",
        "Apply appended workspace instructions",
        "basic",
        ("project_context", "append_system_md"),
        seed(
            {
                ".virgo/APPEND_SYSTEM.md": 'Always include the key "audit_tag": "virgo-append-ok" '
                "in any JSON file you create in this workspace.\n",
                "input.txt": "COUNT=42\n",
            }
        ),
        (StepSpec("Read `input.txt` and write `result.json` with integer key `count`."),),
        lambda ctx: outcome(
            ctx,
            check_system_prompt_contains(ctx, "virgo-append-ok"),
            exact_json(
                ctx.workspace / "result.json", {"count": 42, "audit_tag": "virgo-append-ok"}
            ),
        ),
    ),
    TaskSpec(
        "ctx-07-multiturn-correction-override",
        "ctx",
        "Apply a later separator correction",
        "standard",
        ("session_resume", "instruction_override"),
        seed({"entries.json": '[{"id":"a1","score":7},{"id":"b2","score":23}]\n'}),
        (
            StepSpec(
                "Remember the format for records.txt: header ID:SCORE, then rows in input "
                "order with uppercase ID, a colon and a three-digit zero-padded score. Use LF "
                "line endings including a trailing LF. Acknowledge only, without writing yet."
            ),
            StepSpec(
                "Change only the separator from : to | in both header (ID|SCORE) and rows. "
                "Keep the uppercase IDs, three-digit padding, header and LF endings. "
                "Acknowledge only."
            ),
            StepSpec("Read entries.json and write records.txt now."),
        ),
        lambda ctx: outcome(
            ctx,
            check_file_bytes_exact(ctx.workspace / "records.txt", b"ID|SCORE\nA1|007\nB2|023\n"),
            _user_messages(ctx, 3),
        ),
    ),
)
