"""Private Python target process. Stdout carries length-prefixed JSON replies."""

import asyncio
import inspect
import json
import os
import sys
from pathlib import Path

from agenteval._config import load_callable
from agenteval.protocol.utp import canonical_json

from .adapters import TrialContext


async def main():
    # Keep arbitrary SUT prints, including native stdout writes, off the response pipe.
    with os.fdopen(os.dup(1), "wb") as replies:
        os.dup2(2, 1)
        task = json.loads(sys.stdin.buffer.readline())
        if sys.argv[1] == "--grade":
            from agenteval.graders import GraderContext, build_grader
            from agenteval.storage import AgentEvalStore

            with AgentEvalStore(Path(task["store_dir"])) as store:
                context = GraderContext.from_store(
                    store, task["run_id"], task["trial_id"], task["task"]
                )
                grade = await build_grader(task["spec"]).grade(context)
                replies.write(grade.model_dump_json().encode())
            return
        ctx = TrialContext(
            run_id=os.environ["AGENTEVAL_RUN_ID"],
            trial_id=os.environ["AGENTEVAL_TRIAL_ID"],
            workdir=Path.cwd(),
            trace_out=Path(os.environ["AGENTEVAL_TRACE_OUT"]),
            **task,
        )
        entry = sys.argv[1]
        module = entry.rsplit(":", 1)[0]
        if module.endswith(".py"):
            sys.path.insert(0, str(Path(module).parent))
        fn = load_callable(entry)
        for line in sys.stdin.buffer:
            req = json.loads(line)
            ctx.turn_idx = req["turn_idx"]
            ctx.conversation[:] = req["conversation"]
            result = fn(req["message"], ctx) if req["multi_turn"] else fn(ctx)
            if inspect.isawaitable(result):
                result = await result
            body = canonical_json(result).encode()
            replies.write(len(body).to_bytes(8, "big") + body)
            replies.flush()


if __name__ == "__main__":
    asyncio.run(main())
