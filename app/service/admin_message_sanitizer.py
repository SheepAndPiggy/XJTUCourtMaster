"""管理员留言富文本清洗（白名单方式）。

管理员可以在留言面板里写带格式的 HTML（加粗、链接、列表等），这些内容会
渲染给普通用户看。直接在服务端回显未经处理的 HTML 存在 XSS 风险，因此这里
用严格的标签/属性白名单做一次服务端清洗；前端另有 DOMPurify 作为第二道防线。

设计取舍：
- 不引入 bleach 等额外依赖（项目 requirements 里没有），用标准库 html.parser
  实现一个最小白名单清洗器，行为可预期、无外部依赖。
- 只允许展示型标签，禁止 script/style/iframe/表单等；所有事件属性
  (onclick 等)与 javascript:/data: 协议一律剥离。
- 允许的标签即使结构不合法也安全（只做标签级过滤，不做 DOM 修复）。
"""

from __future__ import annotations

import html
from html.parser import HTMLParser
from typing import List

#: 允许保留的标签（展示型，最小集合）
ALLOWED_TAGS = frozenset(
    {
        "p", "br", "hr",
        "strong", "b", "em", "i", "u", "s", "del", "ins",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "ul", "ol", "li",
        "blockquote", "pre", "code",
        "table", "thead", "tbody", "tr", "th", "td",
        "span", "div",
        "a",
    }
)

#: 允许的属性（按标签）
ALLOWED_ATTRS = {
    "a": {"href", "title", "target", "rel"},
    "span": {"class"},
    "div": {"class"},
    "th": {"colspan", "rowspan"},
    "td": {"colspan", "rowspan"},
}
#: 任意放行标签都可以带的通用属性（无）
ALLOWED_GLOBAL_ATTRS: set[str] = set()

#: 允许的 URL 协议
SAFE_URL_PREFIXES = ("http://", "https://", "mailto:", "/", "#")

VOID_TAGS = frozenset({"br", "hr"})


def _is_safe_url(value: str) -> bool:
    v = (value or "").strip().lower()
    if not v:
        return False
    if v.startswith("javascript:") or v.startswith("data:") or v.startswith("vbscript:"):
        return False
    return v.startswith(SAFE_URL_PREFIXES)


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self._stack: List[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            return
        allowed = ALLOWED_ATTRS.get(tag, set()) | ALLOWED_GLOBAL_ATTRS
        parts = [tag]
        for key, value in attrs:
            k = (key or "").lower()
            if k not in allowed:
                continue
            if value is None:
                continue
            if k == "href":
                if not _is_safe_url(value):
                    continue
            if k == "target":
                continue  # 统一在下方补 rel/target
            if k == "class":
                # class 仅允许字母数字下划线连字符空格，防样式注入
                if not all(c.isalnum() or c in "-_ " for c in value):
                    continue
            parts.append(f'{k}="{html.escape(str(value), quote=True)}"')
        if tag == "a":
            parts.append('rel="noopener noreferrer"')
            parts.append('target="_blank"')
        if tag in VOID_TAGS:
            self.out.append("<" + " ".join(parts) + ">")
            return
        self.out.append("<" + " ".join(parts) + ">")
        self._stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        # 只闭合栈顶匹配的标签，避免畸形嵌套把结构搞乱
        if tag in self._stack:
            while self._stack:
                top = self._stack.pop()
                self.out.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data):
        self.out.append(html.escape(data, quote=False))

    def handle_comment(self, data):
        return  # 注释一律丢弃


def sanitize_admin_message_html(value: str) -> str:
    """清洗管理员留言 HTML，返回可直接安全渲染的字符串。"""
    if value is None:
        return ""
    raw = str(value)
    if not raw.strip():
        return ""
    parser = _Sanitizer()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        # 解析失败时退化为纯文本转义，绝不原样输出
        return html.escape(raw, quote=False)
    # 补齐未闭合标签
    while parser._stack:
        parser.out.append(f"</{parser._stack.pop()}>")
    return "".join(parser.out)
