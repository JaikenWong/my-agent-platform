"""Check Studio's actual exported script in the upstream plugin with its test AgentRuns fixture."""

import json
import subprocess
from pathlib import Path

import pytest
from test_workflow_plugin import context, done, launch, waiting

pytest_plugins = ['test_workflow_plugin']

pytestmark = pytest.mark.asyncio


def plan(second="reviewer", pause=False):
    source = Path(__file__).resolve().parents[1] / "console/workflows.js"
    args = [
        dict(ref="lead_agent", instruction="整理证据"),
        dict(ref=second, instruction="核对结论", pause=pause),
    ]
    generate = source.read_text() + '\nconsole.log(JSON.stringify(workflowPlan("差旅报销",JSON.parse(process.argv[1]))));'
    return json.loads(subprocess.check_output(["node", "-e", generate, json.dumps(args)]))


async def test_handoff_and_retry(plugin):
    payload = plan()
    first = await launch(plugin, **payload)
    run = first["run_id"]
    record = await done(plugin, run)
    assert record["status"] == "completed"
    assert record["result"]["echo"]["previous"]["echo"]["instruction"] == "整理证据"
    assert all(s["thread_id"] and s["run_id"] for s in record["steps"])
    assert (await launch(plugin, **payload))["run_id"] == run
    assert len(plugin[3].starts) == 2
    with pytest.raises(ValueError):
        await plugin[1]["get"]({"run_id": run}, context(plugin[3], "bob"))


async def test_agent_not_allowed(plugin):
    run = (await launch(plugin, **plan(second="other")))["run_id"]
    assert (await done(plugin, run))["status"] == "failed"
    assert len(plugin[3].starts) == 1


@pytest.mark.parametrize("cancel", [True, False])
async def test_handoff_checkpoint(plugin, cancel):
    _, actions, _, runs = plugin
    run = (await launch(plugin, **plan(pause=True)))["run_id"]
    paused = await waiting(plugin, run, "paused")
    assert paused["status"] == "paused"
    assert len(runs.starts) == 1
    if cancel:
        await actions["cancel"]({"run_id": run}, context(runs))
        assert (await done(plugin, run))["status"] == "cancelled"
        assert len(runs.starts) == 1
    else:
        await actions["resume"](
            {"run_id": run, "step_id": "pause1", "attempt": 1, "fingerprint": paused["fingerprint"]},
            context(runs),
        )
        assert (await done(plugin, run))["status"] == "completed"
        assert len(runs.starts) == 2
