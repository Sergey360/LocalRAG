"""Isolated integration probe; outputs modes and booleans only, never hashes."""
import json
import os
from pathlib import Path
import stat
import sys

from localrag.runtime.auth import KeyStore
from localrag.domain.errors import ServiceError


source = Path("/run/secrets/localrag_api_keys")
source_mode = stat.S_IMODE(source.stat().st_mode)
if sys.argv[1] == "raw":
    try:
        KeyStore.load(str(source))
        accepted = True
    except ValueError:
        accepted = False
    print(json.dumps({"source_mode": oct(source_mode), "accepted": accepted}))
elif sys.argv[1] == "staged":
    target = Path(os.environ["LOCALRAG_API_KEYS_FILE"])
    store = KeyStore.load(str(target))
    # Tokens are fixed synthetic fixture values, unrelated to live credentials.
    assert store.authorize("Bearer query-fixture-token-0000000000000001", "query") == "query"
    assert store.authorize("Bearer admin-fixture-token-0000000000000002", "admin") == "admin"
    try:
        store.authorize("Bearer query-fixture-token-0000000000000001", "admin")
        query_admin_denied = False
    except ServiceError:
        query_admin_denied = True
    rejected_modes = []
    permission_fixture = target.parent / "permission-fixture.json"
    permission_fixture.write_bytes(target.read_bytes())
    for mode in (0o444, 0o660):
        permission_fixture.chmod(mode)
        try:
            KeyStore.load(str(permission_fixture))
        except ValueError:
            rejected_modes.append(oct(mode))
    permission_fixture.chmod(0o440)
    KeyStore.load(str(permission_fixture))
    permission_fixture.unlink()
    try:
        os.seteuid(65534)
        try:
            source.read_bytes()
            source_access_denied = False
        except PermissionError:
            source_access_denied = True
    finally:
        os.seteuid(0)
    print(json.dumps({"source_mode": oct(source_mode), "target_mode": oct(stat.S_IMODE(target.stat().st_mode)),
                      "source_parent_mode": oct(stat.S_IMODE(source.parent.stat().st_mode)),
                      "target_parent_mode": oct(stat.S_IMODE(target.parent.stat().st_mode)),
                      "staged": target != source, "authorized": True,
                      "query_admin_denied": query_admin_denied, "rejected_modes": rejected_modes,
                      "service_readable_0440_accepted": True, "source_access_denied_to_other_uid": source_access_denied}))
