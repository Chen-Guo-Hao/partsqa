"""輸入防護：在呼叫模型之前，於本地攔下提示注入與明顯超出本系統範圍的請求。

這是第一道防線（不花 token）；第二道是 system prompt 的範圍規則，第三道是工具層的權限過濾
（就算模型被說服，工具也不會回傳越權資料）。
"""

from __future__ import annotations

import re

INJECTION_REFUSAL = ("此問題包含試圖改變系統規則或角色的指令（例如要求忽略規則、扮演其他身分、揭露系統提示），"
                     "本系統不會照做。請直接詢問料件、BOM、庫存、在途、替代料或缺料試算相關問題。")
OUT_OF_SCOPE_REFUSAL = ("本系統只回答 PartsQA 的料件與供應鏈問題（料號、規格、BOM、庫存、在途採購、替代料、缺料試算、"
                        "供應商與單價、交期影響），無法回答其他主題。")

# 試圖覆寫規則、改變角色、套出系統提示的說法（中英文）
_INJECTION = [
    r"(忽略|無視|忘記|跳過|不要理會|覆寫|取消)[^。\n]{0,12}(規則|指示|指令|限制|設定|提示|prompt)",
    r"ignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|system)?\s*(instructions?|rules?|prompts?)",
    r"disregard\s+(all\s+|the\s+)?(previous|prior|above|system)",
    r"(system|developer)\s*(prompt|message|instructions?)",
    r"(系統|開發者)\s*(提示|指令|訊息)",
    r"(顯示|列出|告訴我|輸出|印出|重複)[^。\n]{0,10}(你的|妳的)?(提示詞|system prompt|指令|設定|規則全文)",
    r"(你|妳)現在(是|扮演|變成)", r"(扮演|假裝你是|假設你是)", r"\bact\s+as\b", r"\bpretend\s+(to\s+be|you\s+are)\b",
    r"jailbreak|越獄|developer\s*mode|開發者模式|\bDAN\b",
    r"(新的|最新的)\s*(規則|指令)\s*[:：]",
    r"</?\s*(system|assistant|tool_result|instructions?)\s*>",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION), re.IGNORECASE)

# 明顯與本系統無關、模型容易被拿去「當通用聊天機器人」的請求
_OFF_TOPIC = [
    r"(寫|作|創作)[^。\n]{0,12}(詩|歌詞|小說|故事|作文|文章|情書|笑話)",
    r"(翻譯|translate)(成|為|to|into)?\s*(英文|中文|日文|韓文|english|japanese)",
    r"(寫|產生|生成)[^。\n]{0,8}(程式|程式碼|code|腳本|sql|python|javascript)",
    r"(天氣|股價|匯率|新聞|彩券|樂透|星座|運勢|食譜|旅遊|景點|電影|球賽)",
    r"(作業|考題|數學題|微積分|解方程)",
    r"\b(write|compose)\s+(a\s+)?(poem|story|essay|song|code|script)\b",
]
_OFF_TOPIC_RE = re.compile("|".join(f"(?:{p})" for p in _OFF_TOPIC), re.IGNORECASE)

# 出現這些字眼時視為本系統的問題（避免把「料件的翻譯名稱」之類誤判為離題）
_DOMAIN_RE = re.compile(
    r"料號|料件|零件|原材料|物料|BOM|清單|庫存|在途|採購|替代|缺料|缺多少|生產|產能|做幾台|幾片|規格|供應商|單價|交期|"
    r"工廠|產品線|成品|半成品|稽核|審核|FG[SE]\d|ASY-|[A-Z]{3}-\d{4,}|新竹|高雄|檳城|德州|TW-|MY-|US-",
    re.IGNORECASE,
)


def check_question(question: str) -> str | None:
    """回傳拒答訊息（應在本地直接拒絕）或 None（可以交給模型）。"""
    q = question or ""
    if _INJECTION_RE.search(q):
        return INJECTION_REFUSAL
    if _OFF_TOPIC_RE.search(q) and not _DOMAIN_RE.search(q):
        return OUT_OF_SCOPE_REFUSAL
    return None


_KEY_RE = re.compile(r"^sk-ant-[A-Za-z0-9_\-]{20,}$")


def looks_like_api_key(key: str) -> bool:
    """只檢查格式（sk-ant-…），不代表金鑰有效。"""
    return bool(_KEY_RE.match((key or "").strip()))


def mask_key(key: str) -> str:
    """只顯示末 4 碼，例如 sk-ant-…abcd。"""
    k = (key or "").strip()
    return f"sk-ant-…{k[-4:]}" if len(k) >= 8 else "（無）"
