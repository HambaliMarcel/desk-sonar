"""Anthropic-SDK-shaped client for the sewa-leads plugin that talks to the LOCAL Qwen server (127.0.0.1:8081).
Nothing here calls Claude. Only messages.create() is implemented, with the arguments the plugin uses."""
import json
import re
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8081/v1/chat/completions"
ALIAS = "qwen4-35b-a3b"


class _Block:
    type = "text"

    def __init__(self, text):
        self.text = text


class _Usage:
    def __init__(self, i, o):
        self.input_tokens, self.output_tokens = int(i or 0), int(o or 0)


class _Resp:
    def __init__(self, text, finish, usage):
        self.content = [_Block(text)]
        self.stop_reason = "max_tokens" if finish == "length" else "end_turn"
        self.usage = _Usage((usage or {}).get("prompt_tokens"), (usage or {}).get("completion_tokens"))


def _text(c):
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", "") for b in (c or []) if isinstance(b, dict))


class _Messages:
    def __init__(self, timeout):
        self.timeout = timeout

    def create(self, **kw):
        msgs = []
        system = _text(kw.get("system"))
        if system:
            msgs.append({"role": "system", "content": system})
        for m in kw.get("messages") or []:
            msgs.append({"role": m.get("role", "user"), "content": _text(m.get("content"))})
        body = {"model": ALIAS, "messages": msgs, "max_tokens": int(kw.get("max_tokens") or 1024), "temperature": 0.6,
                "top_p": 0.9, "top_k": 20, "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"}}
        fmt = (kw.get("output_config") or {}).get("format") or {}
        schema = fmt.get("schema") if fmt.get("type") == "json_schema" else None
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": schema}}
        try:
            return self._post(body)
        except urllib.error.HTTPError as e:
            if not schema or e.code != 400:
                raise
        body.pop("response_format")                       # grammar rejected the schema: ask for plain JSON instead
        msgs[-1]["content"] += "\n\nBalas HANYA dengan satu objek JSON valid sesuai skema ini, tanpa teks lain:\n" + json.dumps(schema)
        r = self._post(body)
        m = re.search(r"\{.*\}", r.content[0].text, re.S)
        if m:
            r.content[0].text = m.group(0)
        return r

    def _post(self, body):
        req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
        d = json.load(urllib.request.urlopen(req, timeout=self.timeout))
        ch = d["choices"][0]
        return _Resp(ch["message"].get("content") or "", ch.get("finish_reason"), d.get("usage"))


class Anthropic:
    def __init__(self, api_key=None, timeout=60, max_retries=0, **_):
        self.messages = _Messages(max(float(timeout or 60), 90.0))
