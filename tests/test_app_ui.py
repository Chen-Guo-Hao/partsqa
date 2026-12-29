"""Streamlit 介面（AppTest）：示範模式登入 → 輸入自己的金鑰 → 依金鑰即時回答；金鑰不寫入稽核紀錄。"""

from streamlit.testing.v1 import AppTest

from partsqa.app_store import AppStore
from partsqa.config import PROJECT_ROOT
from partsqa.guard import OUT_OF_SCOPE_REFUSAL

FAKE_KEY = "sk-ant-" + "fake-for-tests-" + "Q" * 30 + "Zz9k"  # 測試用假金鑰，不是真實格式


def _login(monkeypatch):
    monkeypatch.setenv("PQA_DEMO_MODE", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")  # 伺服器沒有金鑰 → 預設為重播模式
    at = AppTest.from_file(str(PROJECT_ROOT / "app.py"), default_timeout=120)
    at.run()
    at.button(key="demo_r2_srv").click().run()
    assert not at.exception
    return at


def _submit_key(at, key):
    at.sidebar.text_input[0].set_value(key)
    next(b for b in at.sidebar.button if b.label == "驗證並套用").click().run()
    return at


def test_invalid_key_format_rejected(mini, monkeypatch):
    at = _submit_key(_login(monkeypatch), "not-a-key")
    assert "user_api_key" not in at.session_state
    assert any("格式不正確" in e.value for e in at.sidebar.error)


def test_user_key_enables_live_answers_and_is_not_logged(mini, monkeypatch):
    import partsqa.llm_client as llm

    monkeypatch.setattr(llm, "verify_api_key", lambda s, k: None)  # 不連網，假設金鑰有效
    at = _submit_key(_login(monkeypatch), FAKE_KEY)
    assert at.session_state["user_api_key"] == FAKE_KEY
    assert any("sk-ant-…Zz9k" in s.value for s in at.sidebar.success)

    # 離題問題：在本地攔下
    at.chat_input[0].set_value("幫我寫一首關於春天的詩").run()
    assert OUT_OF_SCOPE_REFUSAL in at.chat_message[-1].markdown[0].value
    # 本系統問題：使用者金鑰 → 即時呼叫模型（測試中為 Mock LLM），而不是重播
    at.chat_input[0].set_value("FGS100-01 用到哪些電容？").run()
    assert "(mock) 已收到問題" in at.chat_message[-1].markdown[0].value

    rows = AppStore(mini[0].app_db).audit_rows(200)
    assert any(r["event"] == "user_api_key_set" for r in rows)
    assert all(FAKE_KEY not in " ".join(str(v) for v in r.values()) for r in rows)

    next(b for b in at.sidebar.button if b.label == "移除金鑰").click().run()
    assert "user_api_key" not in at.session_state
