"""用户回复的展示流，与最终指令提交分开记录。"""
from __future__ import annotations

import json
import re

from spiritscout.core.ids import new_id

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*(?:"|$)|[{}\[\]:,]|[^\s{}\[\]:,]+', re.S)


def preview_fields(raw: str, *, top_level: tuple[str, ...] = ('reply',),
                   steering: bool = True) -> dict[str, str]:
    """读取尚未闭合 JSON 的字符串值，保持转义及容器路径。"""
    stack = []
    result = {}
    for match in _TOKEN.finditer(raw):
        token = match.group()
        if token in ("{", "["):
            path = stack[-1]["path"] + [stack[-1]["key"]] if stack else []
            stack.append({"path": path, "key": 0 if token == "[" else None, "array": token == "["})
        elif token in ("}", "]"):
            if stack:
                stack.pop()
        elif token == ",":
            if stack:
                stack[-1]["key"] = stack[-1]["key"] + 1 if stack[-1]["array"] else None
        elif token.startswith('"') and stack:
            complete = token.endswith('"') and len(token) > 1
            value = token if complete else token + '"'
            while True:
                try:
                    value = json.loads(value)
                    break
                except ValueError:
                    if complete or len(value) <= 2:
                        value = ""
                        break
                    value = value[:-2] + '"'
            current = stack[-1]
            if current["key"] is None and complete:
                current["key"] = value
            else:
                path = current["path"] + [current["key"]]
                if (len(path) == 1 and path[0] in top_level) or (steering and len(path) == 3
                        and path[0] == "steering" and path[2] in ("agent", "hint")):
                    result["/".join(map(str, path))] = value
    return result


class ReplyStream:
    def __init__(self, audit, actor: str):
        self.audit, self.actor = audit, actor
        self.id = new_id("reply")
        self.raw = ""
        self.fields = {}

    def emit(self, status: str) -> None:
        self.audit.log("master.reply_stream", self.actor, {
            "stream_id": self.id, "status": status, "fields": self.fields})

    def __call__(self, kind: str, text: str) -> None:
        if kind == "reset":
            self.raw = ""
            self.fields = {}
            self.emit("reset")
        elif kind == "text":
            self.raw += text
            fields = preview_fields(self.raw)
            if fields != self.fields:
                self.fields = fields
                self.emit("generating")

    def finish(self, status: str) -> None:
        self.emit(status)
