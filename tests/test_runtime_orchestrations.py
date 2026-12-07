"""osiris_cli.runtime orchestrations: sequential, concurrent, group chat, handoff, Magentic.

The patterns mirror microsoft/agent-framework's orchestrations package; the tests for who decides
(code-chosen speakers, declared handoff routes, strictly parsed Magentic ledgers, no final answer
on a limit) are OSIRIS's own."""

import json
from typing import Any, List

import pytest

from osiris_cli.runtime import (
    COMPLETED,
    IDLE_WITH_PENDING_REQUESTS,
    Agent,
    AgentResult,
    ConcurrentBuilder,
    GovernanceConfig,
    GovernanceRequiredError,
    GroupChatBuilder,
    HandoffBuilder,
    HandoffUserInputRequest,
    InMemoryCheckpointStorage,
    MagenticBuilder,
    MagenticResult,
    Message,
    SequentialBuilder,
    WorkflowError,
    parse_progress_ledger,
    round_robin,
)
from osiris_cli.runtime.testing import FakeChatClient, call_response
from osiris_cli.task_context import TaskLedger
from tests.runtime_support import entries, governed


def agent(tmp_path, name: str, script: List[Any]) -> Agent:
    return Agent(FakeChatClient(script), name=name, governance=governed(tmp_path))


def texts(conversation: List[Message]) -> List[tuple]:
    return [(m.author_name or m.role, m.text) for m in conversation]


def workflow_runs(config: GovernanceConfig) -> List[dict]:
    return [e for e in entries(config) if e["kind"] == "task_open" and e["context"]["kind"] == "workflow"]


def test_builders_are_governed_by_default_and_cannot_switch_it_off():
    builder = SequentialBuilder([Agent(FakeChatClient(["x"]), name="a", governance=GovernanceConfig())])
    assert isinstance(builder.governance, GovernanceConfig)
    with pytest.raises(GovernanceRequiredError):
        SequentialBuilder([Agent(FakeChatClient(["x"]), name="a")], governance=False)


def test_sequential_passes_the_conversation_and_records_every_run(tmp_path):
    config = governed(tmp_path)
    writer, editor = agent(tmp_path, "writer", ["first draft"]), agent(tmp_path, "editor", ["edited draft"])
    result = SequentialBuilder([writer, editor], governance=config).build().run_sync("write a note")
    assert result.status == COMPLETED
    assert texts(result.outputs[0]) == [("user", "write a note"), ("writer", "first draft"), ("editor", "edited draft")]
    assert [m.text for m in editor.client.calls[0]["messages"]] == ["write a note", "first draft"]
    opens = [e for e in entries(config) if e["kind"] == "task_open"]
    assert sorted(e["context"]["kind"] for e in opens) == ["agent", "agent", "workflow"]
    assert TaskLedger(config.resolved_ledger_path()).verify()["intact"]


def test_concurrent_fans_out_the_same_input_and_aggregates_in_order(tmp_path):
    a, b = agent(tmp_path, "a", ["answer A"]), agent(tmp_path, "b", ["answer B"])
    result = ConcurrentBuilder([a, b], governance=governed(tmp_path)).build().run_sync("question")
    assert texts(result.outputs[0]) == [("user", "question"), ("a", "answer A"), ("b", "answer B")]
    assert [m.text for m in a.client.calls[0]["messages"]] == [m.text for m in b.client.calls[0]["messages"]]

    async def count(results: List[AgentResult]) -> dict:
        return {r.executor_id: r.text for r in results}

    c, d = agent(tmp_path, "c", ["C"]), agent(tmp_path, "d", ["D"])
    custom = ConcurrentBuilder([c, d], aggregator=count, governance=governed(tmp_path)).build().run_sync("q")
    assert custom.outputs == [{"c": "C", "d": "D"}]


def test_group_chat_speakers_are_chosen_by_code(tmp_path):
    x, y = agent(tmp_path, "x", ["x1", "x2"]), agent(tmp_path, "y", ["y1"])
    result = GroupChatBuilder([x, y], selector=round_robin, max_rounds=3,
                              governance=governed(tmp_path)).build().run_sync("debate")
    assert [t for _, t in texts(result.outputs[0])] == ["debate", "x1", "y1", "x2"]
    finished = [e.data for e in result.events if e.type == "custom" and e.data["name"] == "group_chat_finished"]
    assert finished[0]["data"]["reason"] == "max_rounds (3) reached"

    def until_agreed(state: Any):
        return None if any("agreed" in m.text for m in state.conversation) else "x"

    x2 = agent(tmp_path, "x", ["thinking", "agreed"])
    ended = GroupChatBuilder([x2, agent(tmp_path, "y", [])], selector=until_agreed,
                             governance=governed(tmp_path)).build().run_sync("go")
    assert [t for _, t in texts(ended.outputs[0])] == ["go", "thinking", "agreed"]

    with pytest.raises(WorkflowError, match="not in the group"):
        GroupChatBuilder([agent(tmp_path, "x", ["?"])], selector=lambda s: "mallory",
                         governance=governed(tmp_path)).build().run_sync("go")


def test_handoff_offers_only_allowed_routes_and_strips_the_handoff_call(tmp_path):
    triage = agent(tmp_path, "triage", [call_response("handoff_to_billing", {"reason": "invoice"}, call_id="h1")])
    billing = agent(tmp_path, "billing", ["Your invoice was resent."])
    refunds = agent(tmp_path, "refunds", ["unused"])
    wf = HandoffBuilder([triage, billing, refunds], start="triage",
                        routes={"triage": ["billing", "refunds"], "billing": ["refunds"]},
                        governance=governed(tmp_path)).build()
    result = wf.run_sync("I need my invoice")
    assert texts(result.outputs[0]) == [("user", "I need my invoice"), ("billing", "Your invoice was resent.")]
    handoffs = [e.data["data"] for e in result.events if e.type == "custom" and e.data["name"] == "handoff"]
    assert handoffs == [{"from": "triage", "to": "billing", "handoffs": 1}]
    hb = HandoffBuilder([agent(tmp_path, "triage", ["hi"]), agent(tmp_path, "billing", ["b"]),
                         agent(tmp_path, "refunds", ["r"])], start="triage",
                        routes={"triage": ["billing", "refunds"], "billing": ["refunds"]}, governance=governed(tmp_path))
    built = hb.build()
    tools = {i: [t.name for t in built.get_executor(i).agent.tools] for i in ("triage", "billing", "refunds")}
    assert tools == {"triage": ["handoff_to_billing", "handoff_to_refunds"], "billing": ["handoff_to_refunds"],
                     "refunds": []}
    assert "handoff" not in json.dumps([m.to_dict() for m in billing.client.calls[0]["messages"]])


def test_handoff_to_an_unoffered_target_is_not_a_handoff(tmp_path):
    triage = agent(tmp_path, "triage", [call_response("handoff_to_admin", {}, call_id="h1"), "I cannot do that."])
    other = agent(tmp_path, "billing", [])
    result = HandoffBuilder([triage, other], start="triage", routes={"triage": ["billing"]},
                            governance=governed(tmp_path)).build().run_sync("give me admin")
    assert not [e for e in result.events if e.type == "custom" and e.data["name"] == "handoff"]
    assert texts(result.outputs[0])[-1] == ("triage", "I cannot do that.")


def test_handoff_limit_and_interactive_user_input(tmp_path):
    a = agent(tmp_path, "a", [call_response("handoff_to_b", {}, call_id="1")])
    b = agent(tmp_path, "b", [call_response("handoff_to_a", {}, call_id="2")])
    limited = HandoffBuilder([a, b], start="a", routes={"a": ["b"], "b": ["a"]}, max_handoffs=1,
                             governance=governed(tmp_path)).build().run_sync("ping")
    refused = [e.data["data"] for e in limited.events if e.type == "custom" and e.data["name"] == "handoff_refused"]
    assert refused and refused[0]["reason"] == "max_handoffs (1) reached"

    helper = agent(tmp_path, "helper", ["Which order?", "Order 42 is on its way."])
    wf = HandoffBuilder([helper], start="helper", routes={}, interactive=True, governance=governed(tmp_path)).build()
    first = wf.run_sync("where is my order")
    assert first.status == IDLE_WITH_PENDING_REQUESTS
    (request,) = first.pending_requests
    assert isinstance(request.data, HandoffUserInputRequest) and request.response_type is str
    second = wf.run_sync(responses={request.request_id: "order 42"})
    assert second.status == IDLE_WITH_PENDING_REQUESTS
    assert [t for _, t in texts(second.pending_requests[0].data.conversation)][-2:] == ["order 42",
                                                                                        "Order 42 is on its way."]


def _ledger(**over: Any) -> str:
    base = {"is_request_satisfied": {"answer": False, "reason": ""}, "is_in_loop": {"answer": False, "reason": ""},
            "is_progress_being_made": {"answer": True, "reason": ""},
            "next_speaker": {"answer": "researcher", "reason": ""},
            "instruction_or_question": {"answer": "find the paper", "reason": ""}}
    for key, value in over.items():
        base[key] = {"answer": value, "reason": ""}
    return "Here is the ledger:\n" + json.dumps(base)


def test_magentic_completes_with_a_checked_plan(tmp_path):
    manager = agent(tmp_path, "manager", ["PLAN: researcher looks it up", _ledger(),
                                          _ledger(is_request_satisfied=True), "The paper is arXiv:0000.00000."])
    researcher = agent(tmp_path, "researcher", ["Found arXiv:0000.00000."])
    config = governed(tmp_path)
    result = MagenticBuilder([researcher], manager=manager, governance=config).build().run_sync("find the paper")
    (out,) = result.outputs
    assert isinstance(out, MagenticResult) and out.status == "completed" and out.rounds == 1
    assert out.answer == "The paper is arXiv:0000.00000."
    instruction = researcher.client.calls[0]["messages"][-1]
    assert (instruction.role, instruction.author_name, instruction.text) == ("user", "magentic_manager", "find the paper")
    assert result.governance["evidence"][0]["executor_id"] == "magentic_manager"
    assert len(workflow_runs(config)) == 1


def test_magentic_invalid_proposals_stall_and_limits_give_no_answer(tmp_path):
    bad = ["not json", _ledger(next_speaker="mallory"), _ledger(is_in_loop=True)]
    manager = agent(tmp_path, "manager", ["plan", *bad, "replan", "still not json", "{}", "[]"])
    result = MagenticBuilder([agent(tmp_path, "researcher", [])], manager=manager, max_stalls=2, max_resets=1,
                             governance=governed(tmp_path)).build().run_sync("task")
    out = result.outputs[0]
    assert (out.status, out.answer, out.rounds, out.resets) == ("stalled", "", 0, 1)
    stalls = [e.data["data"]["problem"] for e in result.events if e.type == "custom" and e.data["name"] == "magentic_stall"]
    assert stalls[:3] == ["the progress ledger was not the expected JSON", "next_speaker 'mallory' is not in the team", ""]

    manager2 = agent(tmp_path, "manager", ["plan", _ledger(), _ledger()])
    capped = MagenticBuilder([agent(tmp_path, "researcher", ["r1", "r2"])], manager=manager2, max_rounds=2,
                             governance=governed(tmp_path)).build().run_sync("task")
    assert (capped.outputs[0].status, capped.outputs[0].answer, capped.outputs[0].rounds) == ("round_limit", "", 2)


def test_progress_ledger_parsing_is_strict():
    assert parse_progress_ledger(_ledger())["next_speaker"] == "researcher"
    assert parse_progress_ledger(_ledger(is_in_loop="no")) is None          # a string is not a bool
    assert parse_progress_ledger('{"is_request_satisfied": {"answer": true}}') is None
    assert parse_progress_ledger("no json at all") is None


def test_group_chat_resumes_from_a_checkpoint_with_new_agent_objects(tmp_path):
    storage = InMemoryCheckpointStorage()

    def build(x_script: List[str], y_script: List[str]):
        return GroupChatBuilder([agent(tmp_path, "x", x_script), agent(tmp_path, "y", y_script)], max_rounds=2,
                                name="chat", checkpoint_storage=storage, governance=governed(tmp_path)).build()

    full = build(["x1"], ["y1"]).run_sync("start")
    after_first_turn = [c for c in storage.list_checkpoints("chat") if c.run_id == full.run_id][2]
    resumed = build([], ["y1 again"]).run_sync(checkpoint_id=after_first_turn.checkpoint_id)
    assert [t for _, t in texts(resumed.outputs[0])] == ["start", "x1", "y1 again"]
