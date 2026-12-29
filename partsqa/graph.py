"""LangGraph 問答流程：把「權限檢查 → 呼叫模型 → 執行工具 → 再呼叫模型」寫成一張狀態圖（StateGraph）。

節點：
- policy_gate：依登入角色決定是否可以查詢料件資料；R5 系統管理員在本地直接回覆，不呼叫模型。
- input_guard：在本地攔下提示注入（要求忽略規則、扮演其他身分、揭露系統提示）與明顯離題的請求，不呼叫模型。
- call_model：呼叫 Claude（Messages API + Tool Use + prompt cache），記錄 token 與耗時。
- run_tools：執行模型要求的查詢工具（工具層負責參數驗證、權限過濾與計算）。
- turn_limit：超過最大查詢輪數時結束並提示拆小問題。

條件邊：
- policy_gate → input_guard（可查詢）／END（本地回覆）
- input_guard → call_model（通過）／END（本地拒答）
- call_model → run_tools（模型要求工具）／END（已產生回答、拒答或截斷）
- run_tools → call_model（尚未達輪數上限）／turn_limit

每次提問的執行期物件（登入身分、模型、結果累積器）由 config["configurable"] 傳入，
因此整張圖只需在 QAAgent 建立時編譯一次。
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from .guard import check_question
from .llm_client import call_messages
from .tools import ToolEnv, run_tool

if TYPE_CHECKING:
    from .agent import QAAgent

R5_ANSWER = "您目前登入的角色為系統管理員（R5），依職責分離原則只能管理帳號、啟動資料清理與查閱稽核紀錄，無法查看任何料件資料。"
MAX_TURNS_ANSWER = "已達最大查詢輪數，請將問題拆小後再試。"


class QAState(TypedDict, total=False):
    messages: list[dict]       # 送給模型的對話（含工具呼叫與工具結果）
    pending_tools: list[dict]  # 模型這一輪要求執行的工具 [{id, name, input}]
    turns: int                 # 已呼叫模型的次數
    answer: str
    ok: bool                   # 是否正常完成（False 時 QAAgent 可改用升級模型重做）


def _rt(config: RunnableConfig) -> dict:
    return config["configurable"]


def build_qa_graph(agent: QAAgent):
    """建立並編譯問答狀態圖。"""

    def policy_gate(state: QAState, config: RunnableConfig) -> QAState:
        rt = _rt(config)
        if not rt["ctx"].can_see_parts:
            rt["res"].model = "local-policy"
            return {"answer": R5_ANSWER, "ok": True}
        return {}

    def input_guard(state: QAState, config: RunnableConfig) -> QAState:
        # 本地攔下提示注入與明顯離題的請求，不呼叫模型
        refusal = check_question(state["messages"][-1]["content"])
        if refusal:
            rt = _rt(config)
            rt["res"].model = "local-guard"
            rt["res"].guard_blocked = True
            return {"answer": refusal, "ok": True}
        return {}

    def call_model(state: QAState, config: RunnableConfig) -> QAState:
        rt = _rt(config)
        res, model, ctx = rt["res"], rt["model"], rt["ctx"]
        params = {"model": model, "max_tokens": agent.s.llm_max_tokens, "system": agent.system_blocks(ctx),
                  "tools": agent.tools, "messages": state["messages"]}
        if agent.s.effort:
            params["output_config"] = {"effort": agent.s.effort}
        t_call = time.time()
        resp = call_messages(agent.client, **params)
        res.usage.add(model, resp.usage)
        u = resp.usage
        res.llm_calls.append({"model": model, "stop_reason": resp.stop_reason, "ms": int((time.time() - t_call) * 1000),
                              "input": (getattr(u, "input_tokens", 0) or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
                              + (getattr(u, "cache_creation_input_tokens", 0) or 0),
                              "output": getattr(u, "output_tokens", 0) or 0})
        turns = state.get("turns", 0) + 1
        if resp.stop_reason == "refusal":
            return {"turns": turns, "pending_tools": [], "answer": "模型拒絕回答此請求（refusal）。", "ok": False}
        tool_uses = [b for b in resp.content if getattr(b, "type", "") == "tool_use"]
        if resp.stop_reason != "tool_use" or not tool_uses:
            text = "\n".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            if resp.stop_reason == "max_tokens":
                text += "\n\n（回答因長度上限被截斷）"
            return {"turns": turns, "pending_tools": [], "answer": text or "（模型未產生文字回答）", "ok": bool(text)}
        # 原樣保留 assistant 內容（含 thinking 區塊），下一輪才能接上工具結果
        assistant = {"role": "assistant", "content": [b.model_dump(mode="json", exclude_none=True) for b in resp.content]}
        return {"turns": turns, "messages": [*state["messages"], assistant],
                "pending_tools": [{"id": tu.id, "name": tu.name, "input": dict(tu.input)} for tu in tool_uses]}

    def run_tools(state: QAState, config: RunnableConfig) -> QAState:
        rt = _rt(config)
        env = ToolEnv(engine=agent.engine, scope=agent.scope, ctx=rt["ctx"])
        results = []
        for tu in state["pending_tools"]:
            out, tlog = run_tool(env, tu["name"], tu["input"])
            rt["res"].tool_logs.append(tlog)
            results.append({"type": "tool_result", "tool_use_id": tu["id"],
                            "content": json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str),
                            **({"is_error": True} if tlog["status"] in {"error", "invalid_args"} else {})})
        # 同一輪的所有工具結果放在同一則 user 訊息
        return {"messages": [*state["messages"], {"role": "user", "content": results}], "pending_tools": []}

    def turn_limit(state: QAState, config: RunnableConfig) -> QAState:
        return {"answer": MAX_TURNS_ANSWER, "ok": False}

    def after_policy(state: QAState) -> str:
        return END if state.get("answer") else "input_guard"

    def after_guard(state: QAState) -> str:
        return END if state.get("answer") else "call_model"

    def after_model(state: QAState) -> str:
        return "run_tools" if state.get("pending_tools") else END

    def after_tools(state: QAState) -> str:
        return "turn_limit" if state.get("turns", 0) >= agent.s.agent_max_turns else "call_model"

    g = StateGraph(QAState)
    g.add_node("policy_gate", policy_gate)
    g.add_node("input_guard", input_guard)
    g.add_node("call_model", call_model)
    g.add_node("run_tools", run_tools)
    g.add_node("turn_limit", turn_limit)
    g.add_edge(START, "policy_gate")
    g.add_conditional_edges("policy_gate", after_policy, {"input_guard": "input_guard", END: END})
    g.add_conditional_edges("input_guard", after_guard, {"call_model": "call_model", END: END})
    g.add_conditional_edges("call_model", after_model, {"run_tools": "run_tools", END: END})
    g.add_conditional_edges("run_tools", after_tools, {"call_model": "call_model", "turn_limit": "turn_limit"})
    g.add_edge("turn_limit", END)
    return g.compile()


def run_qa_graph(graph, agent: QAAgent, ctx, question: str, history: list[dict], model: str, res) -> tuple[str, bool]:
    """執行一次問答；回傳 (回答, 是否正常完成)。"""
    # 只保留最近 4 輪的純文字問答，控制 context 長度
    messages = [*history[-8:], {"role": "user", "content": question}]
    config: RunnableConfig = {"configurable": {"ctx": ctx, "model": model, "res": res},
                              # 每輪最多經過 call_model + run_tools 兩個節點，另留 policy_gate / turn_limit 的餘裕
                              "recursion_limit": agent.s.agent_max_turns * 2 + 4}
    out = graph.invoke({"messages": messages, "turns": 0, "pending_tools": []}, config=config)
    return out.get("answer", ""), bool(out.get("ok"))
