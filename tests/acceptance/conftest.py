"""Opt-in HTTP checks for an isolated candidate, without importing its backend."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.fixture(scope="session")
def candidate_process(tmp_path_factory):
    if os.environ.get("LOCALRAG_RUN_MANAGED_ACCEPTANCE") != "1":
        yield None
        return
    from managed import CandidateProcess
    process = CandidateProcess(tmp_path_factory.mktemp("actual-http-candidate"))
    try:
        process.start()
        yield process
    finally:
        process.stop()


@pytest.fixture(scope="session")
def contract_client_factory(candidate_process):
    from managed import ContractClient

    url = os.environ.get("LOCALRAG_ACCEPTANCE_URL", "").rstrip("/")
    if candidate_process:
        url = candidate_process.url
    if not url:
        pytest.skip("isolated candidate not supplied; acceptance has not run")
    parsed = urlsplit(url)
    if (
        (not candidate_process and os.environ.get("LOCALRAG_ACCEPTANCE_FIXTURE") != "1")
        or parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port in (None, 7860, 11434)
        or parsed.username is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        pytest.fail("acceptance requires an explicitly isolated loopback fixture port")
    key_file = str(candidate_process.client_secret) if candidate_process else os.environ.get("LOCALRAG_ACCEPTANCE_CLIENT_KEYS_FILE")
    if not key_file:
        pytest.fail("isolated client key file required")
    keys = json.loads(Path(key_file).read_text(encoding="utf-8"))
    if not all(isinstance(keys.get(role), str) and keys[role] for role in ("query", "admin")):
        pytest.fail("isolated client key file must contain query and admin strings")

    log = candidate_process.state / "structured.jsonl" if candidate_process else None
    return lambda: ContractClient(url, keys, log)


@pytest.fixture
def candidate(contract_client_factory, request):
    client = contract_client_factory()
    yield client
    request.node.user_properties.append(("api_http", json.dumps({
        "server_log_checked": client.log is not None and bool(client.exchanges), "exchanges": client.exchanges,
    })))
