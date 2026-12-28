"""Ollama HTTP contract. The caller supplies the HTTP client and request ID."""
import json


# Ollama reports integer nanoseconds and token counts on the final response.
# Never forward the response object, prompt, context or arbitrary provider fields.
_USAGE_FIELDS = {
    "total_duration": "ollama_total_ns",
    "load_duration": "ollama_load_ns",
    "prompt_eval_duration": "ollama_prompt_eval_ns",
    "prompt_eval_count": "ollama_prompt_tokens",
    "prompt_eval_cached_count": "ollama_cached_prompt_tokens",
    "eval_duration": "ollama_eval_ns",
    "eval_count": "ollama_output_tokens",
}


def should_disable_thinking(model_name: str | None) -> bool:
    name = str(model_name or "").strip().lower().rsplit("/", 1)[-1]
    return name.startswith(("qwen3", "qwen4", "gemma4", "granite4.2"))


def build_ollama_generate_payload(model_name: str, prompt: str) -> dict:
    # Prefer the most likely wording for factual answers and language repairs.
    payload = {"model": model_name, "prompt": prompt, "stream": False, "options": {"temperature": 0}}
    if should_disable_thinking(model_name):
        payload["think"] = False
    return payload


def _require_ok(response):
    response.raise_for_status()
    # Neither a redirect nor a partial response confirms an operation.
    if response.status_code != 200:
        raise ValueError("Unexpected model service response status.")


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated JSON field")
    return fields


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


def _decode_json(raw: bytes):
    # Decode the original bytes. Replacement characters or last-key-wins
    # parsing could turn a damaged result into a successful operation.
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields,
                          parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError("Invalid model service JSON.") from None


class OllamaBackend:
    def __init__(self, base_url, http):
        self.base_url = base_url.rstrip("/")
        self.http = http

    @staticmethod
    def model_key(name: str) -> str:
        """Match local model identities. Never use this to grant query rights."""
        name = name.lower().removeprefix("https://").removeprefix("http://")
        # Ollama normalizes source suffixes for pull/delete. A registry port
        # is not a tag. Keep cloud manifests separate from the local model.
        if name.endswith(":local"):
            name = name.removesuffix(":local")
        elif name.endswith(":cloud") and ":" in name.removesuffix(":cloud").rsplit("/", 1)[-1]:
            name = name.removesuffix(":cloud") + "-cloud"
        if "/" not in name:
            name = "library/" + name
        if name.count("/") == 1:
            name = "registry.ollama.ai/" + name
        if ":" not in name.rsplit("/", 1)[-1]:
            name += ":latest"
        return name

    def inventory(self, headers=None):
        response = self.http.get(f"{self.base_url}/api/tags", headers=headers, timeout=10,
                                 allow_redirects=False)
        _require_ok(response)
        data = _decode_json(response.content)
        if not isinstance(data, dict) or "error" in data or not isinstance(data.get("models"), list):
            raise ValueError("Invalid model inventory.")
        for item in data["models"]:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not name.strip() or name.strip() != name:
                raise ValueError("Invalid model inventory entry.")
        return data["models"]

    def generate(self, model, prompt, headers=None, *, usage: dict[str, int] | None = None,
                 timeout: float | None = None):
        if usage is not None:
            usage.clear()
        options = {"json": build_ollama_generate_payload(model, prompt),
                   "timeout": 300 if timeout is None else timeout}
        if headers:
            options["headers"] = headers
        response = self.http.post(f"{self.base_url}/api/generate", allow_redirects=False, **options)
        _require_ok(response)
        data = _decode_json(response.content)
        # Ollama also sets done=true at the token limit. When the optional
        # reason is present, only a normal stop can supply a complete answer.
        if (not isinstance(data, dict) or "error" in data or data.get("done") is not True
                or data.get("done_reason", "stop") != "stop"
                or not isinstance(data.get("response"), str) or not data["response"].strip()
                or not isinstance(data.get("model"), str) or self.model_key(data["model"]) != self.model_key(model)):
            raise ValueError("Invalid or incomplete model response.")
        if usage is not None:
            for key, field in _USAGE_FIELDS.items():
                value = data.get(key)
                if type(value) is int and 0 <= value < 2**63:
                    usage[field] = value
        return data["response"]

    def pull(self, model, headers=None):
        """Yield progress only. Successful exhaustion requires a terminal success event."""
        with self.http.post(f"{self.base_url}/api/pull", json={"model": model, "stream": True},
                            headers=headers, stream=True, timeout=(10, 1800), allow_redirects=False) as response:
            _require_ok(response)
            finished = False
            for line in response.iter_lines():
                if not line or not line.strip():
                    continue
                event = _decode_json(line)
                if finished or not isinstance(event, dict):
                    raise ValueError("Invalid model pull stream.")
                if "error" in event:
                    # Preserve the local Web UI's translated not-found diagnostic.
                    if "pull model manifest: file does not exist" in str(event["error"]):
                        raise ValueError("pull model manifest: file does not exist")
                    raise ValueError("Model pull failed.")
                status = event.get("status")
                if not isinstance(status, str) or not status.strip():
                    raise ValueError("Invalid model pull status.")
                finished = status == "success"
                if not finished:
                    yield event
            if not finished:
                raise ValueError("Model pull did not finish.")

    def delete(self, model, headers=None):
        response = self.http.delete(f"{self.base_url}/api/delete", json={"model": model},
                                    headers=headers, timeout=60, allow_redirects=False)
        _require_ok(response)
