"""One question to the local Qwen server. Nothing asked here leaves this PC."""
import json
import re
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8081/v1/chat/completions"
MODEL = "qwen4-35b-a3b"


def ask(system, messages, max_tokens, timeout, schema=None):
    """The answer as text or, with a JSON schema, as the object it describes. Raises when there is no usable answer.
    `messages` is the question, or a whole chat as a list of {"role", "content"}."""
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    body = {"model": MODEL, "messages": [{"role": "system", "content": system}, *messages], "max_tokens": max_tokens,
            "temperature": 0.6, "top_p": 0.9, "top_k": 20, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"}}
    if not schema:
        return _post(body, timeout)
    form = {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": schema}}
    try:
        return json.loads(_post({**body, "response_format": form}, timeout))
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
    # the server could not turn the schema into a grammar: ask for plain JSON instead
    body["messages"][-1] = {**messages[-1], "content": messages[-1]["content"] + "\n\nBalas HANYA dengan satu objek JSON valid "
                            "sesuai skema ini, tanpa teks lain:\n" + json.dumps(schema)}
    return json.loads(re.search(r"\{.*\}", _post(body, timeout), re.S).group())


def _post(body, timeout):
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"].get("content") or ""
