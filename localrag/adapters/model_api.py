"""Small OpenAI-compatible clients for the two independent model roles."""
import math

import requests
from langchain_core.embeddings import Embeddings

from localrag.adapters.ollama import _decode_json
from localrag.domain.errors import ServiceError
from localrag.domain.models import ModelOperation
from localrag.runtime.execution import remaining_query_time
from localrag.runtime.settings import ModelAPI


def _unavailable():
    return ServiceError("dependency_unavailable", "The model API is unavailable.", 503, True)


def _request(api: ModelAPI, path: str, payload=None):
    """Send only this role's credentials. Never forward a redirect or upstream diagnostics."""
    headers = {"Accept": "application/json"}
    if api.key:
        headers["Authorization"] = "Bearer " + api.key
    timeout = 10 if payload is None else 300
    budget = remaining_query_time()
    if budget is not None:
        timeout = min(timeout, budget)
    try:
        # Do not let requests replace the provider token with credentials from .netrc.
        with requests.Session() as session:
            session.trust_env = False
            response = session.request("GET" if payload is None else "POST", api.base_url + path,
                                       headers=headers, json=payload, timeout=timeout, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError()
        data = _decode_json(response.content)
        if not isinstance(data, dict) or "error" in data:
            raise ValueError()
    except (requests.RequestException, ValueError, OverflowError):
        remaining_query_time()
        raise _unavailable() from None
    return data


class AnswerAPI:
    def __init__(self, api: ModelAPI):
        self.api = api

    @staticmethod
    def model_key(name: str) -> str:
        # Third-party IDs are case-sensitive and have no implicit Ollama tags.
        return name

    def inventory(self):
        rows = _request(self.api, "/models").get("data")
        if not isinstance(rows, list):
            raise _unavailable()
        names = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise _unavailable()
            try:
                name = ModelOperation(model=row["id"]).model
            except ValueError:
                # A mixed catalogue can include IDs outside LocalRAG's v1 grammar.
                continue
            names[name] = {"name": name, "source": "api"}
        return list(names.values())

    def generate(self, model: str, prompt: str) -> str:
        result = _request(self.api, "/chat/completions", {
            "model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
        })
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise _unavailable()
        message = choices[0].get("message")
        if (choices[0].get("finish_reason") != "stop" or not isinstance(message, dict)
                or message.get("refusal") or message.get("tool_calls")
                or not isinstance(message.get("content"), str) or not message["content"].strip()):
            raise _unavailable()
        return message["content"]


class EmbeddingAPI(Embeddings):
    def __init__(self, api: ModelAPI, model: str):
        self.api = api
        self.model = model
        self.dimension: int | None = None

    def _batch(self, texts: list[str]) -> list[list[float]]:
        data = _request(self.api, "/embeddings", {
            "model": self.model, "input": texts, "encoding_format": "float",
        }).get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise _unavailable()
        vectors = [[] for _ in texts]
        dimension = self.dimension
        for row in data:
            if not isinstance(row, dict):
                raise _unavailable()
            index, vector = row.get("index"), row.get("embedding")
            if (type(index) is not int or not 0 <= index < len(texts) or vectors[index]
                    or not isinstance(vector, list) or not vector
                    or any(type(value) not in (int, float) for value in vector)):
                raise _unavailable()
            if dimension is None:
                dimension = len(vector)
            if len(vector) != dimension:
                raise _unavailable()
            try:
                norm = math.hypot(*vector)
            except OverflowError:
                raise _unavailable() from None
            if not norm or not math.isfinite(norm):
                raise _unavailable()
            vectors[index] = [value / norm for value in vector]
        self.dimension = dimension
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for start in range(0, len(texts), 32):
            vectors.extend(self._batch(texts[start:start + 32]))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self._batch([text])[0]
