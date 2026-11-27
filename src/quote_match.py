"""인용 대조: LLM 이 베꼈다는 문장이 원문에 그대로 있는지 (function_spec/에디터2.md 결정 14).

모양 차이(공백·줄바꿈·따옴표·쉼표·마크다운)는 무시하고, 숫자는 부호·소수점까지 같은 것만 인정한다.
숫자를 앞뒤 #으로 감싼 한 덩어리로 바꾸므로 단순 포함 비교로도 다음이 구별된다.

    "4억원"   → "#4#억원"
    "104억원" → "#104#억원"      (4억원을 포함하지 않는다)
    "100 200" → "#100##200#"    (100200 과 다르다)
    "(1,234)" → "#-1234#"       (회계 표기 음수)

뜻을 바꾸는 자르기("증가하지 않았다" → "증가")는 잡지 못한다.
"""

from __future__ import annotations

import html
import re
import unicodedata

MIN_QUOTE = 8  # 글자·숫자 기준. 이보다 짧으면 원문 어디서든 우연히 맞는다

_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
_TOKEN = re.compile(
    rf"\(\s*(?P<paren>{_NUM})\s*\)"  # (1,234) = 음수
    rf"|(?P<sign>(?<![\w%)\]])[-−–]|△\s*)?(?P<num>{_NUM})"  # -12 · △12. 10-15 의 -는 범위
    r"|(?P<word>[^\W\d_]+)"
    r"|(?P<symbol>[%$€¥£▲▼])"  # 뜻이 있는 기호만 남긴다
)
_LINK_URL = re.compile(r"\]\([^()\s\]]*\)")  # [글자](주소) 의 주소
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>\n]{0,200}>")
_CIRCLED = re.compile(r"[①-⑳]")  # 그냥 두면 ①4억 이 14억 이 된다
# 떨어진 문장을 이어 인용할 때의 경계. 말줄임(...)은 경계가 아니다
_SENTENCE_END = re.compile(r"(?:(?<!\.)\.|[!?])[\"'”’)\]]*\s+|\n+")


def normalize(text: str) -> str:
    """비교용 글자열로 바꾼다."""
    text = _HTML_TAG.sub(" ", html.unescape(text))
    text = _LINK_URL.sub("] ", text)
    text = unicodedata.normalize("NFKC", _CIRCLED.sub(" ", text))
    out = []
    for m in _TOKEN.finditer(text):
        if m["paren"]:
            out.append(f"#-{m['paren'].replace(',', '')}#")
        elif m["num"]:
            sign = "-" if m["sign"] else ""
            out.append(f"#{sign}{m['num'].replace(',', '')}#")
        else:
            out.append(m["word"] or m["symbol"])
    return "".join(out)


def quote_in_source(quote: str, segments: list[str]) -> bool:
    """인용이 원문의 이어진 구간 안에 있나. 통째로 보고, 없으면 문장마다 본다."""
    whole = normalize(quote)
    if _too_short(whole):
        return False
    targets = [normalize(s) for s in segments]
    if any(whole in t for t in targets):
        return True
    parts = [p for s in _SENTENCE_END.split(quote) if (p := normalize(s))]
    # 문장으로 나눌 때는 조각마다 길이를 본다 ("2." 같은 조각은 아무 데나 맞는다)
    return len(parts) > 1 and all(not _too_short(p) and any(p in t for t in targets) for p in parts)


def _too_short(normalized: str) -> bool:
    return len(normalized.replace("#", "")) < MIN_QUOTE
