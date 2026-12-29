"""RESTful API（FastAPI）：把問答、查詢工具、人工審核、資料清理與稽核提供給其他系統呼叫。

- 與 Streamlit 介面、MCP 伺服器共用同一套 QAAgent、Tool Registry 與權限過濾（業務邏輯只有一份）。
- 驗證：POST /api/v1/auth/token 以帳號密碼（bcrypt）換取 Bearer token；之後每個請求帶
  Authorization: Bearer <token>。角色與範圍一律以帳號資料為準。
- HTTP 狀態碼：401 未登入或 token 無效、403 角色無權限、404 資源不存在、422 參數錯誤、503 尚未清理資料。
- 每次 API 查詢寫入稽核紀錄（event=api_tool / question / review_* / cleaning_run）。
- 互動式文件：/docs（Swagger UI）、/openapi.json。

啟動：uvicorn partsqa.api:app --port 8000
"""

# 注意：不使用 `from __future__ import annotations`，FastAPI 需要在執行期解析 create_app 內定義的依賴型別
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .agent import QAAgent
from .app_store import AppStore
from .auth import login
from .cleaning import run_cleaning
from .config import Settings, get_settings
from .permissions import ROLE_NAMES, Scope, UserCtx
from .report import write_cleaning_report
from .service import build_engine, review_queue
from .tools import TOOL_MAP, ToolEnv, run_tool, tool_schemas

API_PREFIX = "/api/v1"
TOKEN_TTL_S = 8 * 3600
MAX_HISTORY_MESSAGES = 20


# ====================================================================== 請求／回應模型
class TokenRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    role: str
    scope: str


class MessageRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000, description="問題（繁體中文）")


class ReviewDecision(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str = Field(default="", max_length=500)


class ShortageRequest(BaseModel):
    root: str
    qty: int
    plant: str
    prod_date: str | None = None
    include_open_po: bool = False
    include_alternates: bool = False
    ref_des: str | None = None
    only_parts: list[str] | None = None


class LeadTimeRequest(BaseModel):
    part_no: str
    change_from: str
    new_lead_time_days: int
    old_lead_time_days: int | None = None


# ====================================================================== 執行期狀態
@dataclass
class _Session:
    ctx: UserCtx
    expires_at: float


@dataclass
class ApiState:
    """API 程序內共用的物件：設定、AppStore、引擎與 Agent（清理或審核後重新載入）、登入 token、對話紀錄。"""

    settings: Settings
    store: AppStore
    client: object | None = None
    _agent: QAAgent | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    sessions: dict[str, _Session] = field(default_factory=dict)
    conversations: dict[tuple[str, str], list[dict]] = field(default_factory=dict)

    def agent(self) -> QAAgent:
        with self._lock:
            if self._agent is None:
                try:
                    engine = build_engine(self.settings, self.store)
                except FileNotFoundError as e:
                    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "尚未產生清理後資料，請由系統管理員（R5）執行資料清理。") from e
                self._agent = QAAgent(engine, self.store, self.settings, client=self.client)
            return self._agent

    def reload(self) -> None:
        with self._lock:
            self._agent = None

    def issue_token(self, ctx: UserCtx) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            # 順便清掉過期 token
            for t in [t for t, s in self.sessions.items() if s.expires_at < now]:
                del self.sessions[t]
            self.sessions[token] = _Session(ctx, now + TOKEN_TTL_S)
        return token

    def resolve(self, token: str) -> UserCtx | None:
        s = self.sessions.get(token)
        if s is None or s.expires_at < time.time():
            self.sessions.pop(token, None)
            return None
        return s.ctx


_bearer = HTTPBearer(auto_error=False)


class UTF8JSONResponse(JSONResponse):
    """明確標示 charset，避免 Windows PowerShell 5.1 等客戶端把中文當成 ISO-8859-1 解碼。"""

    media_type = "application/json; charset=utf-8"


def create_app(settings: Settings | None = None, client=None) -> FastAPI:
    """建立 FastAPI 應用；client 可注入 MockLLM（測試用）。"""
    s = settings or get_settings()
    state = ApiState(settings=s, store=AppStore(s.app_db), client=client)
    app = FastAPI(title="PartsQA API", version="1.1.0", default_response_class=UTF8JSONResponse,
                  description="AI 伺服器料件智慧問答系統的 RESTful API。先以 POST /api/v1/auth/token 取得 Bearer token。")
    app.state.api = state

    # ------------------------------------------------------------------ 依賴：登入與角色
    def current_user(cred: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> UserCtx:
        ctx = state.resolve(cred.credentials) if cred else None
        if ctx is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未登入或 token 已失效", headers={"WWW-Authenticate": "Bearer"})
        return ctx

    User = Annotated[UserCtx, Depends(current_user)]

    def require_role(ctx: UserCtx, *roles: str) -> None:
        if ctx.role not in roles:
            state.store.audit(username=ctx.username, role=ctx.role, event="api_denied", denied_count=1)
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"此功能僅限 {'/'.join(roles)}，您的角色為 {ctx.role}")

    def call_tool(ctx: UserCtx, name: str, args: dict) -> dict:
        """執行查詢工具並把工具狀態轉成 HTTP 狀態碼。"""
        agent = state.agent()
        out, log = run_tool(ToolEnv(engine=agent.engine, scope=Scope(agent.engine), ctx=ctx), name, args)
        state.store.audit(username=ctx.username, role=ctx.role, event="api_tool", tools=[log],
                          denied_count=int(log["status"] == "denied"))
        if log["status"] == "denied":
            raise HTTPException(status.HTTP_403_FORBIDDEN, out.get("message", "依權限不提供"))
        if log["status"] == "invalid_args":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, out.get("detail", out))
        if log["status"] == "error":
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, out.get("error", "工具執行失敗"))
        return out

    def drop_none(d: dict) -> dict:
        return {k: v for k, v in d.items() if v is not None}

    # ------------------------------------------------------------------ 系統
    @app.get("/health", tags=["系統"], summary="健康檢查")
    def health() -> dict:
        return {"status": "ok", "clean_db_ready": s.clean_db.exists(), "llm": "mock" if s.use_mock_llm else
                ("configured" if s.has_api_key else "not_configured")}

    # ------------------------------------------------------------------ 驗證
    @app.post(f"{API_PREFIX}/auth/token", response_model=TokenResponse, tags=["驗證"], summary="以帳號密碼取得 Bearer token")
    def create_token(body: TokenRequest) -> TokenResponse:
        ctx = login(state.store, body.username, body.password)
        if ctx is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "帳號或密碼錯誤（連續失敗 5 次將鎖定 5 分鐘）")
        return TokenResponse(access_token=state.issue_token(ctx), expires_in=TOKEN_TTL_S, role=ctx.role, scope=ctx.scope)

    @app.delete(f"{API_PREFIX}/auth/token", status_code=status.HTTP_204_NO_CONTENT, tags=["驗證"], summary="登出（使 token 失效）")
    def revoke_token(ctx: User, cred: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)]) -> None:
        state.sessions.pop(cred.credentials, None)
        state.store.audit(username=ctx.username, role=ctx.role, event="logout")

    @app.get(f"{API_PREFIX}/me", tags=["驗證"], summary="目前登入者")
    def me(ctx: User) -> dict:
        return {"username": ctx.username, "role": ctx.role, "role_name": ROLE_NAMES[ctx.role], "scope": ctx.scope,
                "can_see_parts": ctx.can_see_parts}

    # ------------------------------------------------------------------ 問答（對話資源）
    @app.post(f"{API_PREFIX}/conversations", status_code=status.HTTP_201_CREATED, tags=["問答"], summary="建立對話")
    def create_conversation(ctx: User) -> dict:
        cid = uuid.uuid4().hex[:12]
        state.conversations[(ctx.username, cid)] = []
        return {"conversation_id": cid}

    def _conversation(ctx: UserCtx, cid: str) -> list[dict]:
        conv = state.conversations.get((ctx.username, cid))
        if conv is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "找不到此對話（對話只屬於建立者本人）")
        return conv

    @app.get(f"{API_PREFIX}/conversations/{{cid}}/messages", tags=["問答"], summary="列出對話內容")
    def list_messages(cid: str, ctx: User) -> dict:
        return {"conversation_id": cid, "messages": _conversation(ctx, cid)}

    @app.post(f"{API_PREFIX}/conversations/{{cid}}/messages", tags=["問答"], summary="在對話中提問（可追問，沿用前文條件）")
    def post_message(cid: str, body: MessageRequest, ctx: User) -> dict:
        conv = _conversation(ctx, cid)
        res = state.agent().ask(ctx, body.question, list(conv), conversation_id=cid)
        conv += [{"role": "user", "content": body.question}, {"role": "assistant", "content": res.answer}]
        del conv[:-MAX_HISTORY_MESSAGES]
        return {"conversation_id": cid, "trace_id": res.trace_id, "answer": res.answer, "model": res.model,
                "tools": [{"tool": t["tool"], "status": t["status"], "ms": t["ms"]} for t in res.tool_logs],
                "usage": {"input_tokens": res.usage.total_input, "output_tokens": res.usage.output_tokens,
                          "cost_usd": res.usage.cost_usd, "llm_calls": res.usage.calls},
                "latency_ms": res.latency_ms, "error": res.error}

    # ------------------------------------------------------------------ 料件資源（直接呼叫確定性工具，不經過 LLM）
    @app.get(f"{API_PREFIX}/parts/{{part_no}}", tags=["料件"], summary="料號主檔與屬性")
    def get_part(part_no: str, ctx: User) -> dict:
        return call_tool(ctx, "get_part_info", {"part_nos": [part_no]})

    @app.get(f"{API_PREFIX}/parts/{{part_no}}/bom", tags=["料件"], summary="BOM（單階或多階展開）")
    def get_bom(part_no: str, ctx: User, full: bool = False, commodity: str | None = None, ref_des: str | None = None,
                prod_date: str | None = None) -> dict:
        return call_tool(ctx, "get_bom", drop_none({"part_no": part_no, "full": full, "commodity": commodity,
                                                    "ref_des": ref_des, "prod_date": prod_date}))

    @app.get(f"{API_PREFIX}/parts/{{part_no}}/where-used", tags=["料件"], summary="反查上階與受影響成品")
    def where_used(part_no: str, ctx: User, prod_date: str | None = None) -> dict:
        return call_tool(ctx, "where_used", drop_none({"part_no": part_no, "prod_date": prod_date}))

    @app.get(f"{API_PREFIX}/parts/{{part_no}}/stock", tags=["料件"], summary="可用庫存與在途採購")
    def get_stock(part_no: str, ctx: User, plant: Annotated[str, Query(description="工廠代碼，例如 TW-HC")],
                  prod_date: str | None = None) -> dict:
        return call_tool(ctx, "get_stock_and_transit", drop_none({"part_no": part_no, "plant": plant, "prod_date": prod_date}))

    @app.get(f"{API_PREFIX}/parts/{{part_no}}/alternates", tags=["料件"], summary="替代料判斷（規則 A1–A12）")
    def get_alternates(part_no: str, ctx: User, parent: str | None = None, finished_good: str | None = None,
                       plant: str | None = None, prod_date: str | None = None) -> dict:
        return call_tool(ctx, "check_alternates", drop_none({"part_no": part_no, "parent": parent, "finished_good": finished_good,
                                                             "plant": plant, "prod_date": prod_date}))

    @app.get(f"{API_PREFIX}/parts/{{part_no}}/price", tags=["料件"], summary="供應商與單價（依角色遮蔽）")
    def get_price(part_no: str, ctx: User) -> dict:
        return call_tool(ctx, "get_supplier_price", {"part_nos": [part_no]})

    @app.post(f"{API_PREFIX}/shortage-checks", tags=["試算"], summary="缺料試算與最多可做數量")
    def shortage_check(body: ShortageRequest, ctx: User) -> dict:
        return call_tool(ctx, "shortage_check", drop_none(body.model_dump()))

    @app.post(f"{API_PREFIX}/lead-time-impacts", tags=["試算"], summary="交期拉長的影響評估")
    def lead_time_impact(body: LeadTimeRequest, ctx: User) -> dict:
        return call_tool(ctx, "lead_time_impact", drop_none(body.model_dump()))

    @app.get(f"{API_PREFIX}/tools", tags=["工具"], summary="可用查詢工具與參數 schema")
    def list_tools(ctx: User) -> dict:
        return {"tools": tool_schemas()}

    @app.post(f"{API_PREFIX}/tools/{{name}}", tags=["工具"], summary="以工具名稱直接執行（參數同 LLM 工具定義）")
    def invoke_tool(name: str, args: dict, ctx: User) -> dict:
        if name not in TOOL_MAP:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"未知工具：{name}")
        return call_tool(ctx, name, args)

    # ------------------------------------------------------------------ R4 人工審核
    @app.get(f"{API_PREFIX}/reviews", tags=["人工審核"], summary="待人工確認清單（R4，限負責物料類別）")
    def list_reviews(ctx: User, include_decided: bool = False) -> dict:
        require_role(ctx, "R4")
        try:
            df = review_queue(s, ctx, state.store, include_decided=include_decided)
        except FileNotFoundError as e:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "尚未產生清理後資料") from e
        return {"count": len(df), "items": json.loads(df.to_json(orient="records", force_ascii=False))}

    @app.put(f"{API_PREFIX}/reviews/{{review_key}}", tags=["人工審核"], summary="核准或駁回一筆待確認資料（R4）")
    def decide_review(review_key: str, body: ReviewDecision, ctx: User) -> dict:
        require_role(ctx, "R4")
        df = review_queue(s, ctx, state.store, include_decided=True)
        rows = df[df["review_key"] == review_key]
        if rows.empty:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "找不到此項目，或不屬於您負責的物料類別")
        item = rows.iloc[0].to_dict()
        state.store.decide(review_key, body.decision, ctx.username, item, body.note)
        state.store.audit(username=ctx.username, role=ctx.role, event=f"review_{body.decision}", question=review_key)
        state.reload()  # 核准結果立即生效
        return {"review_key": review_key, "decision": body.decision}

    # ------------------------------------------------------------------ R5 系統管理
    @app.post(f"{API_PREFIX}/cleaning-runs", status_code=status.HTTP_201_CREATED, tags=["系統管理"], summary="執行資料清理（R5）")
    def create_cleaning_run(ctx: User) -> dict:
        require_role(ctx, "R5")
        try:
            stats = run_cleaning(s.data_dir, s.clean_db, s.report_dir)
        except FileNotFoundError as e:
            state.store.audit(username=ctx.username, role=ctx.role, event="cleaning_failed", error=str(e))
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
        write_cleaning_report(stats, s.report_dir)
        counts = {k: {x: v[x] for x in ["raw_rows", "ok", "invalid", "pending"]} for k, v in stats["counts"].items()}
        state.store.audit(username=ctx.username, role=ctx.role, event="cleaning_run", answer=json.dumps(counts, ensure_ascii=False))
        state.reload()
        # 只回傳筆數與問題代碼，不含任何料件內容（職責分離）
        return {"elapsed_s": stats["elapsed_s"], "review_items": stats["review_items"], "counts": counts,
                "issues": [{k: i[k] for k in ["file", "code", "desc", "count", "handling"]} for i in stats["issues"]]}

    @app.get(f"{API_PREFIX}/audit-logs", tags=["系統管理"], summary="稽核紀錄（R5，不含回答內容）")
    def audit_logs(ctx: User, limit: Annotated[int, Query(ge=1, le=1000)] = 100) -> dict:
        require_role(ctx, "R5")
        rows = [{k: v for k, v in r.items() if k != "answer"} for r in state.store.audit_rows(limit)]
        return {"count": len(rows), "items": rows}

    @app.get(f"{API_PREFIX}/usage", tags=["系統管理"], summary="依模型彙總 token 用量與成本（R5）")
    def usage(ctx: User) -> dict:
        require_role(ctx, "R5")
        return {"items": state.store.usage_summary()}

    return app


def __getattr__(name: str):
    """`uvicorn partsqa.api:app` 時才建立應用（避免 import 時就讀取資料庫）。"""
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
