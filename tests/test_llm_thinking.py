import json
import urllib.error

from jigstream import llm as L


def client(monkeypatch, replies, sent):
    c = L.LLMClient("http://127.0.0.1:9/v1", "qwen3-made-up:8b", max_tokens=1200)
    monkeypatch.setattr(L.LLMClient, "native", set())
    monkeypatch.setattr(L.LLMClient, "no_schema", set())

    def send(self, req):
        sent.append((req.full_url, json.loads(req.data)))
        reply = replies[req.full_url.rsplit("/", 1)[-1]]
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(L.LLMClient, "_send", send)
    return c


def thinking_only():
    return {"choices": [{"finish_reason": "length",
                         "message": {"content": "", "reasoning": "Okay, let me look at this email..."}}]}


def test_empty_reply_from_thinking_switches_to_ollama_api_with_thinking_off(monkeypatch):
    sent = []
    c = client(monkeypatch, {"completions": thinking_only(),
                             "chat": {"message": {"content": '{"kind": "other"}'}}}, sent)
    assert c.chat_json("sys", "email", schema={"type": "object"}) == {"kind": "other"}
    url, body = sent[-1]
    assert url == "http://127.0.0.1:9/api/chat" and body["think"] is False
    assert body["format"] == {"type": "object"} and body["options"]["num_predict"] == 1200
    # From then on it goes straight to Ollama's API.
    sent.clear()
    assert c.chat_json("sys", "email 2", schema={"type": "object"}) == {"kind": "other"}
    assert [u for u, _ in sent] == ["http://127.0.0.1:9/api/chat"]


def test_engine_without_ollama_api_keeps_the_old_path(monkeypatch):
    sent = []
    err = urllib.error.HTTPError("http://127.0.0.1:9/api/chat", 404, "not found", {}, None)
    c = client(monkeypatch, {"completions": thinking_only(), "chat": err}, sent)
    try:
        c.chat_json("sys", "email", schema={"type": "object"})
    except L.LLMError:
        pass
    assert "http://127.0.0.1:9/v1" not in L.LLMClient.native


def test_ollama_engine_starts_on_its_own_api(monkeypatch):
    from jigstream.config import Config
    monkeypatch.setattr(L.LLMClient, "native", set())
    c = L.from_config(Config(llm_base_url="http://127.0.0.1:9/v1", llm_model="qwen3-made-up:8b"))
    assert c.base_url in L.LLMClient.native
    monkeypatch.setattr(L.LLMClient, "native", set())
    L.from_config(Config(llm_engine="mlx", llm_base_url="http://127.0.0.1:8/v1", llm_model="m"))
    assert L.LLMClient.native == set()
