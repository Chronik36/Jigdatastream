"""Minimal client for an OpenAI-compatible chat endpoint (Ollama, LM Studio, llama.cpp)."""

import json
import logging
import re
import time
import urllib.error
import urllib.request


logger = logging.getLogger("jigstream.llm")


class LLMError(RuntimeError):
    pass


def parse_json(text):
    """Pull a JSON object out of a model reply, tolerating code fences or chatter."""
    # Reasoning models (qwen3, deepseek-r1) may prepend their thinking.
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def salvage_json(text):
    """A reply cut off part way (it hit the length cap, say after a long list of items): keep every value that
    finished, close what was left open, and return that object. None when there's nothing to keep."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start = text.find("{")
    if start == -1:
        return None
    stack, cuts, in_str, esc = [], [], False, False
    for i, ch in enumerate(text[start:], start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            if not stack:
                return json.loads(text[start:i + 1])
            cuts.append((i + 1, list(stack)))
        elif ch == ",":
            cuts.append((i, list(stack)))
    for end, open_ in reversed(cuts[-60:]):
        try:
            return json.loads(text[start:end] + "".join(reversed(open_)))
        except json.JSONDecodeError:
            continue
    return None


class LLMClient:
    # Engines that failed on a JSON schema: they get plain JSON mode from then on.
    no_schema = set()
    # Ollama servers where the OpenAI endpoint let the model spend the whole reply thinking (newer Ollama keeps
    # Qwen3's thinking out of `content` and ignores /no_think there): they get Ollama's own /api/chat with
    # think off from then on.
    native = set()

    def __init__(self, base_url, model, api_key="ollama", timeout=180, adapter=None, max_tokens=None):
        self.max_tokens = max_tokens  # caps each reply; None leaves it to the engine
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.adapter = adapter  # a LoRA adapter folder from the Training page (MLX engine only)
        self.ask_again = True  # one more ask when the reply isn't JSON; quick helpers turn it off

    def chat_json(self, system, user, examples=(), schema=None):
        """examples: (email text, correct JSON string) pairs shown to the model before the real email.
        schema: a JSON schema the reply must follow. Ollama then only lets the model write JSON of that shape
        (structured output), so it can't wander into prose or misspell a key; an engine without schema support
        gets plain JSON mode."""
        json_mode = schema or True
        content = self._chat(system, user, examples, json_mode=json_mode)
        try:
            return parse_json(content)
        except json.JSONDecodeError:
            pass
        kept = salvage_json(content)
        if kept is not None:  # cut off part way: what it got through is still right
            logger.info("model %s reply was cut off; kept the part that finished", self.model)
            return kept
        if not self.ask_again:
            raise LLMError(f"Model did not return JSON: {content[:300]}")
        # Empty (it spent the reply thinking) or prose instead of JSON: ask once more, plainly.
        logger.warning("model %s returned unusable output, asking again: %s", self.model, content[:500])
        content = self._chat(system, user + "\n\nReply with the JSON object only: no explanation, no thinking.",
                             examples, json_mode=json_mode)
        try:
            return parse_json(content)
        except json.JSONDecodeError as e:
            kept = salvage_json(content)
            if kept is not None:
                return kept
            logger.warning("model %s returned unusable output: %s", self.model, content[:2000])
            raise LLMError(f"Model did not return JSON: {content[:300]}") from e

    def _send(self, req):
        """POST once; a 500 (the engine's runner restarting) gets one more try after a pause."""
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 2:
                    raise
                logger.warning("model %s: HTTP %s (%s); trying once more", self.model, e.code, _error_text(e))
                time.sleep(5)

    def chat_text(self, system, user, examples=()):
        """A plain-text reply, with any <think> block removed."""
        return re.sub(r"<think>.*?</think>", "", self._chat(system, user, examples), flags=re.S).strip()

    def _chat(self, system, user, examples=(), json_mode=False):
        asked = user
        messages = [{"role": "system", "content": system}]
        for example_user, example_answer in examples:
            messages += [{"role": "user", "content": example_user},
                         {"role": "assistant", "content": example_answer}]
        if "qwen3" in self.model.lower():
            # Qwen3 thinks out loud by default; its /no_think switch keeps the reply to the JSON
            # (parse_json still strips any <think> block that slips through).
            user = f"{user}\n/no_think"
        messages.append({"role": "user", "content": user})
        if self.base_url in self.native and not self.adapter:
            content = self._native(messages, json_mode)
            if content is not None:
                return content
        payload = {"model": self.model, "temperature": 0, "messages": messages}
        if self.max_tokens:
            payload["max_tokens"] = self.max_tokens
        schema = json_mode if isinstance(json_mode, dict) and self.base_url not in self.no_schema else None
        if schema:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "reply", "schema": schema, "strict": True}}
        elif json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.adapter:
            payload["adapters"] = self.adapter
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            body = self._send(req)
        except urllib.error.HTTPError as e:
            if schema:  # 400 "unknown response_format", or a 500 from an engine whose grammar choked on it
                logger.warning("model server at %s failed on a JSON schema (HTTP %s); using JSON mode",
                            self.base_url, e.code)
                self.no_schema.add(self.base_url)
                return self._chat(system, asked, examples, json_mode=True)
            # The engine answered but failed on this request (Ollama gives 500 when its runner crashes or
            # runs out of memory). Say what it said; this is not the engine being off.
            detail = _error_text(e)
            logger.error("model %s failed: HTTP %s %s", self.model, e.code, detail)
            raise LLMError(f"The local model failed on this request (HTTP {e.code}: {detail[:200]}).") from e
        except TimeoutError as e:
            logger.error("model %s took over %ss to answer", self.model, self.timeout)
            raise LLMError(f"The local model took longer than {self.timeout} seconds to answer.") from e
        except (urllib.error.URLError, OSError) as e:  # OSError: connections dropped mid-reply
            logger.error("cannot reach model server at %s: %s", self.base_url, e)
            raise LLMError(
                f"Could not reach the local model at {self.base_url} ({e}). Is Ollama running?"
            ) from e
        try:
            choice = body["choices"][0]
            content = choice["message"]["content"] or ""
            if not content.strip():
                logger.warning("model %s gave an empty reply (finish_reason %s)", self.model,
                               choice.get("finish_reason"))
                thought = choice["message"].get("reasoning") or choice["message"].get("reasoning_content")
                if (thought or choice.get("finish_reason") == "length") and not self.adapter \
                        and self.base_url not in self.native:
                    retry = self._native(messages, json_mode)
                    if retry is not None and retry.strip():
                        logger.info("model %s: thinking turned off through Ollama's own API for %s",
                                    self.model, self.base_url)
                        self.native.add(self.base_url)
                        return retry
            return content
        except (KeyError, IndexError, TypeError) as e:
            logger.warning("model %s returned unusable output: %s", self.model, str(body)[:2000])
            raise LLMError(f"Model did not return JSON: {str(body)[:300]}") from e


    def _native(self, messages, json_mode):
        """Ask through Ollama's own /api/chat with thinking off. None when the server isn't Ollama (or fails),
        so the caller keeps the OpenAI-style reply."""
        root = re.sub(r"/v1$", "", self.base_url)
        payload = {"model": self.model, "messages": messages, "stream": False, "think": False,
                   "options": {"temperature": 0}}
        if self.max_tokens:
            payload["options"]["num_predict"] = self.max_tokens
        if isinstance(json_mode, dict) and self.base_url not in self.no_schema:
            payload["format"] = json_mode
        elif json_mode:
            payload["format"] = "json"
        req = urllib.request.Request(f"{root}/api/chat", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            body = self._send(req)
            return body["message"]["content"] or ""
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
            logger.info("model server at %s has no Ollama /api/chat (%s)", root, e)
            self.native.discard(self.base_url)
            return None


def _error_text(e):
    try:
        text = e.read().decode("utf-8", "replace")
        return str(json.loads(text).get("error", text))
    except Exception:
        return str(e.reason)


def from_config(config):
    """The client for the model chosen on Setup (with its trained adapter, if one is in use)."""
    # Reading an email: the longest real answer (an order with a dozen items) is well under 1200 tokens, and
    # the cap stops a model that starts repeating itself from holding the engine for minutes.
    client = LLMClient(config.llm_base_url, config.llm_model, config.llm_api_key, config.llm_timeout,
                       adapter=config.llm_adapter or None, max_tokens=1200)
    if getattr(config, "llm_engine", "ollama") == "ollama" and not client.adapter:
        # Start on Ollama's own API with thinking off: newer Ollama lets Qwen3 spend a whole reply thinking on
        # the OpenAI endpoint, and finding that out costs a minute on the first email after every start. A
        # server without /api/chat drops back to the OpenAI endpoint on its own (_native).
        LLMClient.native.add(client.base_url)
    return client


def installed_models(base_url, timeout=5):
    """Model names the local server has, or None if it isn't running."""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/models", timeout=timeout) as resp:
            return [m.get("id") for m in json.load(resp).get("data", [])]
    except (urllib.error.URLError, OSError, ValueError):
        return None
