from __future__ import annotations

import hashlib

from finance_context.store.paths import job_id_for as job_id_for


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
