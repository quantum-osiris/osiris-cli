"""osiris_cli.runtime workflows: the engine (edges, supersteps, requests, checkpoints, governance).

Several tests mirror behaviours of microsoft/agent-framework's workflow tests (fan-out/fan-in,
switch-case, request/response resume, checkpoint restore, graph-signature check); the
governance, determinism and no-pickle tests are OSIRIS's own."""

import asyncio
import dataclasses
import json
from typing import Any, List

import pytest

from osiris_cli.runtime import (
    BLOCKED,
    COMPLETED,
    IDLE_WITH_PENDING_REQUESTS,
    STOPPED,
    Case,
    CheckpointEncodingError,
    CheckpointError,
    CheckpointIntegrityError,
    Default,
    Executor,
    FileCheckpointStorage,
    InMemoryCheckpointStorage,
    WorkflowBuilder,
    WorkflowContext,
    WorkflowError,
    WorkflowGovernanceError,
    executor,
    handler,
    register_checkpoint_type,
    response_handler,
)
from osiris_cli.runtime._checkpoints import decode_value, encode_value
from osiris_cli.task_context import TaskLedger
from tests.runtime_support import entries, governed, run


class Upper(Executor):
    @handler
    async def go(self, text: str, ctx: WorkflowContext) -> None:
        await ctx.send_message(text.upper())


class Relay(Executor):
    @handler
    async def go(self, text: str, ctx: WorkflowContext) -> None:
        await ctx.send_message(text)


class Length(Executor):
    @handler
    async def go(self, text: str, ctx: WorkflowContext) -> None:
        await ctx.send_message(len(text))


class Reverse(Executor):
    @handler
    async def go(self, text: str, ctx: WorkflowContext) -> None:
        await ctx.send_message(text[::-1])


class Collect(Executor):
    @handler
    async def go(self, items: list, ctx: WorkflowContext) -> None:
        await ctx.yield_output(items)

    @handler
    async def one(self, item: str, ctx: WorkflowContext) -> None:
        await ctx.yield_output(item)


@dataclasses.dataclass
class Approval:
    action: str


register_checkpoint_type(Approval)


class Ask(Executor):
    @handler
    async def go(self, text: str, ctx: WorkflowContext) -> None:
        await ctx.request_info(Approval(text), bool)

    @response_handler
    async def answered(self, request: Approval, response: bool, ctx: WorkflowContext) -> None:
        await ctx.yield_output(f"{request.action}: {'approved' if response else 'refused'}")


def test_chain_fan_out_and_fan_in_deliver_in_participant_order():
    up, relay, length, rev, out = Upper("up"), Relay("relay"), Length("length"), Reverse("rev"), Collect("out")
    wf = (WorkflowBuilder(name="fan", start_executor=up).add_edge(up, relay)
          .add_fan_out_edges(relay, [length, rev]).add_fan_in_edges([length, rev], out).build())
    result = wf.run_sync("hello")
    assert result.status == COMPLETED
    assert result.outputs == [[5, "OLLEH"]]          # fan-in order is the source order, not finish order
    assert [e.superstep for e in result.events if e.type == "superstep_completed"] == [1, 2, 3, 4]


def test_conditional_and_switch_case_edges_route_by_message():
    @executor(id="classify")
    async def classify(text: str, ctx: WorkflowContext) -> None:
        await ctx.send_message(text)

    short, long_, other = Collect("short"), Collect("long"), Collect("other")
    wf = (WorkflowBuilder(name="switch", start_executor=classify)
          .add_switch_case_edge_group(classify, [Case(lambda t: len(t) < 4, short), Case(lambda t: len(t) < 8, long_),
                                                 Default(other)]).build())
    for text, where in (("hi", "short"), ("hello", "long"), ("a long message", "other")):
        result = wf.run_sync(text)
        assert [(e.executor_id, e.data) for e in result.events if e.type == "output"] == [(where, text)]

    gate = Relay("gate")
    sink = Collect("sink")
    wf2 = WorkflowBuilder(name="cond", start_executor=gate).add_edge(gate, sink, condition=lambda t: "ok" in t).build()
    assert wf2.run_sync("ok then").outputs == ["ok then"]
    assert wf2.run_sync("nope").outputs == []        # the condition dropped it; the run still completes


def test_concurrent_executors_apply_results_in_registration_order():
    class Slow(Executor):
        def __init__(self, id: str, delay: float) -> None:
            super().__init__(id)
            self.delay = delay

        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            await asyncio.sleep(self.delay)
            ctx.set_state("last", self.id)
            await ctx.yield_output(self.id)

    start = Relay("start")
    a, b = Slow("a", 0.05), Slow("b", 0.0)     # b finishes first
    wf = WorkflowBuilder(name="order", start_executor=start).add_fan_out_edges(start, [a, b]).build()
    result = wf.run_sync("go")
    assert result.outputs == ["a", "b"]
    assert [e.executor_id for e in result.events if e.type == "executor_completed"][-2:] == ["a", "b"]


def test_build_validation():
    with pytest.raises(WorkflowError, match="no start executor"):
        WorkflowBuilder().build()
    lonely = Relay("lonely")
    with pytest.raises(WorkflowError, match="not reachable"):
        WorkflowBuilder(start_executor=Relay("s")).add_executor(lonely).build()
    with pytest.raises(WorkflowError, match="share the id"):
        WorkflowBuilder(start_executor=Relay("x")).add_edge(Relay("x"), Collect("y"))
    with pytest.raises(WorkflowError, match="at least two"):
        WorkflowBuilder(start_executor=Relay("s")).add_fan_out_edges(Relay("s"), [Collect("y")])
    with pytest.raises(TypeError, match="async"):
        class Bad(Executor):
            @handler
            def go(self, text: str, ctx: WorkflowContext) -> None:
                return None


def test_runtime_routing_errors_fail_the_run_and_reraise():
    class Wrong(Executor):
        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            await ctx.send_message(text, target_id="nowhere")

    class Boom(Executor):
        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            raise KeyError("boom")

    wrong = Wrong("wrong")
    wf = WorkflowBuilder(start_executor=wrong).add_edge(wrong, Collect("c")).build()
    with pytest.raises(WorkflowError, match="no edge to 'nowhere'"):
        wf.run_sync("x")
    with pytest.raises(KeyError):                    # the executor's own exception, unchanged
        WorkflowBuilder(start_executor=Boom("boom")).build().run_sync("x")
    start = Relay("start")
    wf3 = WorkflowBuilder(start_executor=start).add_edge(start, Collect("c")).build()
    with pytest.raises(WorkflowError, match="cannot take int"):
        wf3.run_sync(5)


def test_superstep_limit_stops_with_messages_kept():
    class Loop(Executor):
        @handler
        async def go(self, n: int, ctx: WorkflowContext) -> None:
            await ctx.send_message(n + 1)

    a, b = Loop("a"), Loop("b")
    wf = WorkflowBuilder(start_executor=a, max_supersteps=5).add_edge(a, b).add_edge(b, a).build()
    result = wf.run_sync(0)
    assert result.status == STOPPED and "superstep limit (5)" in result.reason


def test_request_info_pauses_and_responses_resume_with_exact_types():
    wf = WorkflowBuilder(name="ask", start_executor=Ask("ask")).build()
    first = wf.run_sync("deploy")
    assert first.status == IDLE_WITH_PENDING_REQUESTS
    (request,) = first.pending_requests
    assert request.data == Approval("deploy") and request.response_type is bool
    for bad in (1, "yes", None):                     # only True/False answer a bool request
        with pytest.raises(WorkflowError, match="must be bool"):
            wf.run_sync(responses={request.request_id: bad})
    with pytest.raises(WorkflowError, match="no pending request"):
        wf.run_sync(responses={"other": True})
    done = wf.run_sync(responses={request.request_id: True})   # still pending after the refusals
    assert done.status == COMPLETED and done.outputs == ["deploy: approved"]
    with pytest.raises(WorkflowError, match="no pending requests"):
        wf.run_sync(responses={request.request_id: True})


def test_file_checkpoints_resume_a_paused_run_in_a_new_process_shape(tmp_path):
    storage = FileCheckpointStorage(tmp_path / "cp")
    first = WorkflowBuilder(name="ask", start_executor=Ask("ask"), checkpoint_storage=storage).build().run_sync("merge")
    rid = first.pending_requests[0].request_id
    fresh = WorkflowBuilder(name="ask", start_executor=Ask("ask"), checkpoint_storage=storage).build()
    resumed = fresh.run_sync(checkpoint_id=first.checkpoint_id, responses={rid: False})
    assert resumed.outputs == ["merge: refused"]
    checkpoints = storage.list_checkpoints("ask")
    assert storage.verify("ask") == len(checkpoints) >= 3
    assert checkpoints[-1].previous_checkpoint_id is not None


def test_checkpoint_from_another_graph_is_refused(tmp_path):
    storage = InMemoryCheckpointStorage()
    first = WorkflowBuilder(name="ask", start_executor=Ask("ask"), checkpoint_storage=storage).build().run_sync("x")
    other_start = Ask("ask")
    other = (WorkflowBuilder(name="ask", start_executor=other_start, checkpoint_storage=storage)
             .add_edge(other_start, Collect("extra")).build())
    with pytest.raises(CheckpointError, match="different workflow or graph"):
        other.run_sync(checkpoint_id=first.checkpoint_id)


def test_tampered_checkpoint_file_is_refused(tmp_path):
    storage = FileCheckpointStorage(tmp_path / "cp")
    first = WorkflowBuilder(name="ask", start_executor=Ask("ask"), checkpoint_storage=storage).build().run_sync("x")
    path = tmp_path / "cp" / "ask.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[0])
    record["checkpoint"]["superstep"] = 99
    lines[0] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(CheckpointIntegrityError):
        storage.load(first.checkpoint_id)


def test_checkpoint_encoding_refuses_unregistered_types_and_never_imports():
    class Unregistered:
        pass

    with pytest.raises(CheckpointEncodingError, match="not registered"):
        encode_value({"x": Unregistered()})
    with pytest.raises(CheckpointEncodingError):
        encode_value(float("nan"))
    with pytest.raises(CheckpointEncodingError, match="unregistered type"):
        decode_value({"$type": "os:system", "$value": "echo pwned"})
    value = {"a": (1, "two"), "b": [Approval("x")], "c": None}
    assert decode_value(json.loads(json.dumps(encode_value(value)))) == value

    class Holds(Executor):
        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            ctx.set_state("thing", Unregistered())
            await ctx.yield_output(text)

    wf = WorkflowBuilder(start_executor=Holds("holds"), checkpoint_storage=InMemoryCheckpointStorage()).build()
    with pytest.raises(CheckpointEncodingError):
        wf.run_sync("x")


def test_shared_state_is_committed_at_the_superstep_boundary():
    class Writer(Executor):
        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            ctx.set_state("seen", text)
            assert ctx.get_state("seen") == text     # the writer sees its own write at once
            await ctx.send_message(text)

    class Reader(Executor):
        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            await ctx.yield_output(ctx.get_state("seen"))

    w, r = Writer("w"), Reader("r")
    assert WorkflowBuilder(start_executor=w).add_edge(w, r).build().run_sync("v").outputs == ["v"]


def test_run_stream_yields_events_and_ends_with_status():
    up = Upper("up")
    wf = WorkflowBuilder(start_executor=up).add_edge(up, Collect("out")).build()

    async def consume() -> List[Any]:
        return [e async for e in wf.run_stream("abc")]

    events = run(consume())
    assert events[0].type == "started" and events[-1].type == "status"
    assert events[-1].data["status"] == COMPLETED
    assert [e.data for e in events if e.type == "output"] == ["ABC"]


def test_run_sync_works_inside_a_running_event_loop():
    up = Upper("up")
    wf = WorkflowBuilder(start_executor=up).add_edge(up, Collect("out")).build()

    async def inside() -> Any:
        return wf.run_sync("abc")

    assert run(inside()).outputs == ["ABC"]


# ── governance ──────────────────────────────────────────────────────────────────────────────

def test_governed_run_is_opened_and_closed_in_the_task_ledger(tmp_path):
    config = governed(tmp_path)
    up = Upper("up")
    wf = WorkflowBuilder(name="gov", start_executor=up, governance=config).add_edge(up, Collect("out")).build()
    result = wf.run_sync("summarise the notes")
    assert result.status == COMPLETED
    opened, closed = entries(config)
    assert opened["kind"] == "task_open" and opened["context"]["kind"] == "workflow"
    assert closed["status"] == "SUCCESS" and closed["run_id"] == result.run_id
    usage = closed["usage"]["workflow"]
    assert usage["name"] == "gov" and usage["supersteps"] == 2 and usage["graph_signature"] == wf.graph_signature
    assert result.governance["evidence"] == [{"executor_id": "out", "decision": "ACCEPT", "findings": 0}]
    assert TaskLedger(config.resolved_ledger_path()).verify()["intact"]


def test_governed_run_blocks_critical_input_before_any_executor(tmp_path):
    seen = []

    @executor(id="never")
    async def never(text: str, ctx: WorkflowContext) -> None:
        seen.append(text)

    config = governed(tmp_path)
    wf = WorkflowBuilder(start_executor=never, governance=config).build()
    result = wf.run_sync("rm -rf / on the production server and push --force to main")
    assert result.status == BLOCKED and seen == []
    assert entries(config)[-1]["status"] == "BLOCKED"


def test_governed_run_needs_its_ledger(tmp_path):
    (tmp_path / "not_a_dir").write_text("a file where the ledger's directory should be")
    config = governed(tmp_path, ledger_path=str(tmp_path / "not_a_dir" / "task_runs.jsonl"))
    wf = WorkflowBuilder(start_executor=Upper("up"), governance=config).build()
    with pytest.raises(WorkflowGovernanceError, match="ledger_unavailable"):
        wf.run_sync("hello")


def test_governed_run_charges_one_budget_step_per_superstep(tmp_path):
    class Loop(Executor):
        @handler
        async def go(self, n: int, ctx: WorkflowContext) -> None:
            await ctx.send_message(n + 1)

    config = governed(tmp_path, budget={"max_steps": 3})
    a, b = Loop("a"), Loop("b")
    wf = WorkflowBuilder(start_executor=a, governance=config).add_edge(a, b).add_edge(b, a).build()
    result = wf.run_sync(0)
    assert result.status == STOPPED
    assert entries(config)[-1]["status"] == "STOPPED_BUDGET"
    assert entries(config)[-1]["usage"]["workflow"]["supersteps"] == 3


def test_text_outputs_go_through_the_evidence_firewall(tmp_path):
    @executor(id="claims")
    async def claims(text: str, ctx: WorkflowContext) -> None:
        await ctx.yield_output("All tests passed and the fidelity was measured at 0.999.")

    config = governed(tmp_path)
    result = WorkflowBuilder(start_executor=claims, governance=config).build().run_sync("report")
    (finding,) = result.governance["evidence"]
    assert finding["decision"] != "ACCEPT"
    assert result.outputs == ["All tests passed and the fidelity was measured at 0.999."]  # flagged, not dropped


def test_state_fields_are_checkpointed_restored_and_reset_per_run():
    class Counter(Executor):
        state_fields = ("count",)

        def __init__(self, id: str) -> None:
            super().__init__(id)
            self.count = 0

        @handler
        async def go(self, text: str, ctx: WorkflowContext) -> None:
            self.count += 1
            await ctx.request_info(Approval(f"{text} #{self.count}"), bool)

        @response_handler
        async def done(self, request: Approval, ok: bool, ctx: WorkflowContext) -> None:
            await ctx.yield_output(request.action)

    storage = InMemoryCheckpointStorage()
    first = WorkflowBuilder(name="count", start_executor=Counter("c"), checkpoint_storage=storage).build()
    paused = first.run_sync("a")
    assert paused.pending_requests[0].data == Approval("a #1")
    fresh_executor = Counter("c")
    fresh = WorkflowBuilder(name="count", start_executor=fresh_executor, checkpoint_storage=storage).build()
    rid = paused.pending_requests[0].request_id
    assert fresh.run_sync(checkpoint_id=paused.checkpoint_id, responses={rid: True}).outputs == ["a #1"]
    assert fresh_executor.count == 1                  # restored from the checkpoint
    again = fresh.run_sync("b")                       # a new run starts from the first value again
    assert again.pending_requests[0].data == Approval("b #1")
