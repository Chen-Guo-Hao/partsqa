"""LangGraph 問答流程：節點與條件邊、權限閘門、工具迴圈、輪數上限。"""

from partsqa.agent import QAAgent
from partsqa.app_store import AppStore
from partsqa.graph import MAX_TURNS_ANSWER
from partsqa.llm_client import MockLLM
from partsqa.permissions import UserCtx

R1 = UserCtx("g1", "R1")
R5 = UserCtx("g5", "R5")
SHORTAGE = {"tool": "shortage_check", "input": {"root": "FGS100-01", "qty": 10, "plant": "TW-HC", "prod_date": "2026-11-20"}}


def _agent(mini, engine, script, **env):
    return QAAgent(engine, AppStore(mini[0].app_db), mini[0], client=MockLLM(script))


def test_graph_structure(mini, engine):
    g = _agent(mini, engine, []).graph.get_graph()
    assert {"policy_gate", "input_guard", "call_model", "run_tools", "turn_limit"} <= set(g.nodes)
    edges = {(e.source, e.target) for e in g.edges}
    assert ("__start__", "policy_gate") in edges and ("policy_gate", "input_guard") in edges
    assert ("input_guard", "call_model") in edges and ("input_guard", "__end__") in edges
    assert ("run_tools", "call_model") in edges and ("call_model", "__end__") in edges


def test_policy_gate_answers_locally_for_r5(mini, engine):
    agent = _agent(mini, engine, [])
    res = agent.ask(R5, "CAP-000001 庫存？")
    assert res.model == "local-policy" and "無法查看任何料件資料" in res.answer and agent.client.calls == []


def test_tool_round_trip_through_graph(mini, engine):
    agent = _agent(mini, engine, [SHORTAGE, {"text": "完成"}])
    res = agent.ask(R1, "新竹廠 11/20 做 10 台 FGS100-01 缺什麼？")
    assert res.answer == "完成" and [t["tool"] for t in res.tool_logs] == ["shortage_check"]
    assert [c["stop_reason"] for c in res.llm_calls] == ["tool_use", "end_turn"]


def test_turn_limit_node(mini, engine, monkeypatch):
    monkeypatch.setenv("PQA_AGENT_MAX_TURNS", "2")
    from partsqa.config import get_settings

    s = get_settings()
    # 模型一直要求工具 → 達到 2 輪後由 turn_limit 節點結束（升級模型與主模型相同，不會重做）
    agent = QAAgent(engine, AppStore(s.app_db), s, client=MockLLM([SHORTAGE] * 5))
    res = agent.ask(R1, "一直查")
    assert res.answer == MAX_TURNS_ANSWER and res.usage.calls == 2 and len(res.tool_logs) == 2
