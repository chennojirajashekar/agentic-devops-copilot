"""
Incident State Store - persists workflow results to Azure Cosmos DB
when configured, with an automatic local JSON file fallback.
Uses URL-safe `incident_key` identifiers so full Azure ARM resource IDs
(which contain slashes) work safely in REST endpoints and Cosmos DB IDs.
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


def make_incident_key(incident_id: str) -> str:
    """Derive a stable, URL-safe, collision-resistant key for any incident ID."""
    raw = (incident_id or "").strip()
    if not raw:
        raise ValueError("incident_id must be non-empty.")
    if re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", raw):
        return raw
    tail = raw.rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-zA-Z0-9-]+", "-", tail).strip("-").lower()[:24] or "incident"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


class IncidentStateStore:
    """Stores and retrieves incident workflow records."""

    def __init__(
        self,
        storage_path: Optional[str] = None,
        use_cosmos: Optional[bool] = None,
    ):
        self._lock = threading.Lock()
        self.storage_path = Path(
            storage_path or os.environ.get("STATE_STORE_PATH", "state/incidents.json")
        )
        self.cosmos_endpoint = os.environ.get("COSMOS_ENDPOINT", "")
        self.cosmos_key = os.environ.get("COSMOS_KEY", "")
        self.cosmos_database = os.environ.get("COSMOS_DATABASE", "agentic-devops")
        self.cosmos_container_name = os.environ.get("COSMOS_CONTAINER", "incidents")

        if use_cosmos is None:
            use_cosmos = bool(self.cosmos_endpoint and self.cosmos_key)

        self._container = None
        if use_cosmos and self.cosmos_endpoint and self.cosmos_key:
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
                self._read_json()
            return os.access(self.storage_path.parent, os.W_OK)
        except Exception as exc:
            logger.warning("Local state store health check failed: %s", exc)
            return False

    def save(self, record: dict) -> dict:
        incident_data = record.get("incident", {})
        incident_id = record.get("incident_id") or incident_data.get("incident_id", "")
        if not incident_id:
            raise ValueError("Record must contain an incident_id.")

        key = record.get("incident_key") or make_incident_key(incident_id)
        doc = dict(record)
        doc["id"] = key
        doc["incident_key"] = key
        doc["incident_id"] = incident_id
        doc["updated_at"] = datetime.now(timezone.utc).isoformat()

        if self._container is not None:
            self._container.upsert_item(doc)
            return doc

        with self._lock:
            data = self._read_json()
            data[key] = doc
            self._write_json(data)
        return doc

    def get(self, identifier: str) -> Optional[dict]:
        """Lookup by URL-safe incident_key or original incident_id."""
        if not identifier:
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
                return data[key]
            for doc in data.values():
                if doc.get("incident_id") == identifier:
                    return doc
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
            records = list(self._read_json().values())
        records.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
        return records

    def update(self, identifier: str, **fields) -> Optional[dict]:
        existing = self.get(identifier)
        if existing is None:
            return None
        existing.update(fields)
        return self.save(existing)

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
