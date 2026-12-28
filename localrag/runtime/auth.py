import hashlib
import hmac
import json
import os
import re
from pathlib import Path

from localrag.domain.errors import ServiceError


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


class KeyStore:
    def __init__(self, records: list[tuple[str, str]]):
        self.records = records

    @classmethod
    def load(cls, filename: str | None):
        try:
            if not filename:
                raise ValueError
            # Check permissions on the same file we read, even during rotation.
            with Path(filename).open("rb") as stream:
                if os.name == "posix" and os.fstat(stream.fileno()).st_mode & 0o027:
                    raise ValueError
                content = stream.read(65537)
            if len(content) > 65536:
                raise ValueError
            data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
            if set(data) != {"keys"} or not isinstance(data["keys"], list) or not 1 <= len(data["keys"]) <= 100:
                raise ValueError
            records, ids, hashes = [], set(), set()
            for item in data["keys"]:
                if set(item) != {"id", "role", "sha256"}:
                    raise ValueError
                if not isinstance(item["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item["id"]):
                    raise ValueError
                if item["role"] not in {"query", "admin"} or not isinstance(item["sha256"], str):
                    raise ValueError
                if not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
                    raise ValueError
                if item["id"] in ids or item["sha256"] in hashes:
                    raise ValueError
                ids.add(item["id"])
                hashes.add(item["sha256"])
                records.append((item["sha256"], item["role"]))
            return cls(records)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            raise ValueError("Invalid or inaccessible API key secret file.") from None

    def authorize(self, header: str | None, required: str):
        parts = (header or "").split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not 16 <= len(parts[1]) <= 512:
            raise ServiceError("unauthorized", "A valid Bearer API key is required.", 401)
        digest = hashlib.sha256(parts[1].encode("utf-8")).hexdigest()
        role = None
        for expected, candidate_role in self.records:
            if hmac.compare_digest(digest, expected):
                role = candidate_role
        if role is None:
            raise ServiceError("unauthorized", "A valid Bearer API key is required.", 401)
        if required == "admin" and role != "admin":
            raise ServiceError("forbidden", "Administrative access is required.", 403)
        return role
