"""
Incident State Store - persists workflow results to Azure Cosmos DB
when configured, with an explicit local JSON file backend for single-process
or offline demo use.
Uses URL-safe `incident_key` identifiers so full Azure ARM resource IDs
(which contain slashes) work safely in REST endpoints and Cosmos DB IDs.
Provides optimistic concurrency control via `_version` (local JSON) and
`_etag` (Azure Cosmos DB) through `replace_if_match()`.
"""
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_RESERVED_KEYS = {".", "..", "lookup"}


def make_incident_key(incident_id: str) -> str:
    """Derive a stable, URL-safe, collision-resistant key for any incident ID."""
    raw = (incident_id or "").strip()
    if not raw:
        raise ValueError("incident_id must be non-empty.")
    if raw.lower() not in _RESERVED_KEYS and re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", raw):
        return raw
    tail = raw.rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-zA-Z0-9-]+", "-", tail).strip("-").lower()[:24] or "incident"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


def _is_conflict_error(exc: BaseException) -> bool:
    status_code = getattr(exc, "status_code", None)
    return status_code in (409, 412)


class IncidentStateStore:
    """Stores and retrieves incident workflow records."""

    def __init__(
        self,
        storage_path: Optional[str] = None,
        use_cosmos: Optional[bool] = None,
        allow_local_fallback: bool = False,
    ):
        self._lock = threading.Lock()
        self.storage_path = Path(
            storage_path or os.environ.get("STATE_STORE_PATH", "state/incidents.json")
        )
        self.cosmos_endpoint = os.environ.get("COSMOS_ENDPOINT", "").strip()
        self.cosmos_key = os.environ.get("COSMOS_KEY", "").strip()
        self.cosmos_database = os.environ.get("COSMOS_DATABASE", "agentic-devops").strip()
        self.cosmos_container_name = os.environ.get("COSMOS_CONTAINER", "incidents").strip()
        require_cosmos = os.environ.get("REQUIRE_COSMOS_DB", "false").strip().lower() == "true"

        has_endpoint = bool(self.cosmos_endpoint)
        has_key = bool(self.cosmos_key)
        partial_cosmos = has_endpoint != has_key

        if use_cosmos is not False and partial_cosmos:
            raise RuntimeError(
                "Partial Cosmos DB configuration detected: both COSMOS_ENDPOINT and "
                "COSMOS_KEY must be set together."
            )
        if use_cosmos is True and not (has_endpoint and has_key):
            raise RuntimeError(
                "COSMOS_ENDPOINT and COSMOS_KEY are required when use_cosmos=True."
            )
        if use_cosmos is None and require_cosmos and not (has_endpoint and has_key):
            raise RuntimeError(
                "REQUIRE_COSMOS_DB=true requires COSMOS_ENDPOINT and COSMOS_KEY."
            )

        if use_cosmos is None:
            use_cosmos = has_endpoint and has_key

        self._container = None
        if use_cosmos and has_endpoint and has_key:
            try:
                from azure.cosmos import CosmosClient, PartitionKey

                client = CosmosClient(self.cosmos_endpoint, credential=self.cosmos_key)
                db = client.create_database_if_not_exists(id=self.cosmos_database)
                self._container = db.create_container_if_not_exists(
                    id=self.cosmos_container_name,
                    partition_key=PartitionKey(path="/incident_key"),
                )
                logger.info("IncidentStateStore connected to Azure Cosmos DB.")
            except Exception as exc:
                if not allow_local_fallback:
                    raise RuntimeError(
                        f"Failed to initialize configured Cosmos DB state store: {exc}"
                    ) from exc
                logger.warning(
                    "Cosmos DB init failed (%s); falling back to local JSON store at %s.",
                    exc,
                    self.storage_path,
                )
                self._container = None

        if self._container is None:
            logger.info("IncidentStateStore using local JSON file: %s", self.storage_path)

    @property
    def backend(self) -> str:
        return "cosmos" if self._container is not None else "json"

    def is_healthy(self) -> bool:
        """Verify the backing store is accessible for readiness checks."""
        if self._container is not None:
            try:
                self._container.read()
                return True
            except Exception as exc:
                logger.warning("Cosmos DB health check failed: %s", exc)
                return False
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            if self.storage_path.exists():
                content = self.storage_path.read_text(encoding="utf-8")
                if content.strip():
                    parsed = json.loads(content)
                    if not isinstance(parsed, dict):
                        return False
            return os.access(self.storage_path.parent, os.W_OK)
        except Exception as exc:
            logger.warning("Local state store health check failed: %s", exc)
            return False

    def _prepare_doc(self, record: dict, new_version: int) -> dict:
        incident_data = record.get("incident", {})
        incident_id = record.get("incident_id") or incident_data.get("incident_id", "")
        if not incident_id:
            raise ValueError("Record must contain an incident_id.")
        key = record.get("incident_key") or make_incident_key(incident_id)
        doc = dict(record)
        doc["id"] = key
        doc["incident_key"] = key
        doc["incident_id"] = incident_id
        doc["_version"] = new_version
        doc["updated_at"] = datetime.now(timezone.utc).isoformat()
        return doc

    def save(self, record: dict) -> dict:
        incident_data = record.get("incident", {})
        incident_id = record.get("incident_id") or incident_data.get("incident_id", "")
        if not incident_id:
            raise ValueError("Record must contain an incident_id.")
        key = record.get("incident_key") or make_incident_key(incident_id)

        if self._container is not None:
            expected_etag = record.get("_etag")
            if expected_etag:
                replaced = self.replace_if_match(
                    record,
                    expected_version=int(record.get("_version", 0)),
                    expected_etag=expected_etag,
                )
                if replaced is None:
                    raise RuntimeError(
                        f"Concurrent modification conflict saving Cosmos document '{key}'."
                    )
                return replaced
            doc = self._prepare_doc(record, int(record.get("_version", 0)) + 1)
            saved = self._container.upsert_item(doc)
            return saved if isinstance(saved, dict) else doc

        with self._lock:
            data = self._read_json()
            prev_version = int(data.get(key, {}).get("_version", 0))
            doc = self._prepare_doc(record, prev_version + 1)
            data[key] = doc
            self._write_json(data)
        return doc

    def _replace_if_match_cosmos(
        self,
        key: str,
        record: dict,
        expected_version: Optional[int],
        expected_etag: Optional[str],
    ) -> Optional[dict]:
        new_version = (expected_version or 0) + 1
        doc = self._prepare_doc(record, new_version)
        doc.pop("_etag", None)
        try:
            if expected_version is None and not expected_etag:
                saved = self._container.create_item(body=doc)
            else:
                if not expected_etag:
                    raise RuntimeError(
                        f"Cosmos DB optimistic replace for '{key}' requires expected_etag."
                    )
                from azure.core import MatchConditions

                saved = self._container.replace_item(
                    item=key,
                    body=doc,
                    etag=expected_etag,
                    match_condition=MatchConditions.IfNotModified,
                )
            return saved if isinstance(saved, dict) else doc
        except Exception as exc:
            if _is_conflict_error(exc):
                return None
            raise

    def replace_if_match(
        self,
        record: dict,
        *,
        expected_version: Optional[int] = None,
        expected_etag: Optional[str] = None,
    ) -> Optional[dict]:
        """Atomically insert or replace only if the stored version/etag matches.

        Returns the persisted document (with updated `_version` / `_etag`) on success,
        or `None` when a concurrent writer modified or created the record first.
        """
        incident_data = record.get("incident", {})
        incident_id = record.get("incident_id") or incident_data.get("incident_id", "")
        if not incident_id:
            raise ValueError("Record must contain an incident_id.")
        key = record.get("incident_key") or make_incident_key(incident_id)

        if self._container is not None:
            return self._replace_if_match_cosmos(key, record, expected_version, expected_etag)

        with self._lock:
            data = self._read_json()
            existing = data.get(key)
            if expected_version is None:
                if existing is not None:
                    return None
                new_version = 1
            else:
                if existing is None or int(existing.get("_version", 0)) != expected_version:
                    return None
                new_version = expected_version + 1
            doc = self._prepare_doc(record, new_version)
            data[key] = doc
            self._write_json(data)
            return doc

    def get(self, identifier: str) -> Optional[dict]:
        """Lookup by URL-safe incident_key or original incident_id."""
        if not (identifier or "").strip():
            return None
        key = make_incident_key(identifier)

        if self._container is not None:
            try:
                return self._container.read_item(item=key, partition_key=key)
            except Exception:
                return None

        with self._lock:
            data = self._read_json()
            if key in data:
                return dict(data[key])
            for doc in data.values():
                if doc.get("incident_id") == identifier:
                    return dict(doc)
            return None

    def list_all(self) -> list:
        if self._container is not None:
            query = "SELECT * FROM c ORDER BY c.updated_at DESC"
            return list(
                self._container.query_items(
                    query=query,
                    enable_cross_partition_query=True,
                )
            )

        with self._lock:
            records = [dict(r) for r in self._read_json().values()]
        records.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
        return records

    def update(self, identifier: str, **fields) -> Optional[dict]:
        existing = self.get(identifier)
        if existing is None:
            return None
        updated = dict(existing)
        updated.update(fields)
        saved = self.replace_if_match(
            updated,
            expected_version=existing.get("_version"),
            expected_etag=existing.get("_etag"),
        )
        if saved is None:
            raise RuntimeError(
                f"Concurrent modification conflict updating incident '{identifier}'."
            )
        return saved

    def _read_json(self) -> dict:
        if not self.storage_path.exists():
            return {}
        try:
            content = self.storage_path.read_text(encoding="utf-8")
            return json.loads(content) if content.strip() else {}
        except Exception as exc:
            logger.warning("Failed to read state file %s: %s", self.storage_path, exc)
            return {}

    def _write_json(self, data: dict) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.storage_path.parent),
            prefix=".incidents-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp_name, self.storage_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
