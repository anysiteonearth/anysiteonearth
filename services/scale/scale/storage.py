import json
import base64
import hashlib
import hmac
import secrets
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
import httpx

from .schemas import AnalysisCreate, AnalysisStatus, SceneCreate, TwinCreate


def now() -> datetime:
    return datetime.now(timezone.utc)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Repository(Protocol):
    def check(self) -> None: ...
    def create_analysis(self, request: AnalysisCreate) -> dict[str, Any]: ...
    def get_analysis(self, analysis_id: UUID) -> dict[str, Any] | None: ...
    def claim_analysis(self) -> dict[str, Any] | None: ...
    def update_analysis(self, analysis_id: UUID, **changes: Any) -> None: ...
    def save_feedback(self, feedback: dict[str, Any]) -> UUID: ...
    def save_gps_trace(self, trace: dict[str, Any]) -> UUID: ...
    def list_gps_traces(self, analysis_id: UUID, target_id: str) -> list[dict[str, Any]]: ...
    def revoke_gps_trace(self, trace_id: UUID) -> dict[str, Any] | None: ...
    def save_layers(self, analysis_id: UUID, layers: dict[str, Any]) -> None: ...
    def get_layer(self, analysis_id: UUID, layer_name: str) -> dict[str, Any] | None: ...
    def get_layers(self, analysis_id: UUID) -> dict[str, Any]: ...
    def create_twin(self, request: TwinCreate) -> dict[str, Any]: ...
    def get_twin(self, twin_id: UUID) -> dict[str, Any] | None: ...
    def claim_twin(self) -> dict[str, Any] | None: ...
    def update_twin(self, twin_id: UUID, **changes: Any) -> None: ...
    def create_scene(self, request: SceneCreate) -> dict[str, Any]: ...
    def get_scene(self, scene_id: UUID) -> dict[str, Any] | None: ...
    def claim_scene(self) -> dict[str, Any] | None: ...
    def update_scene(self, scene_id: UUID, **changes: Any) -> None: ...
    def authorize_scene(self, scene_id: UUID, token: str, edit: bool = False) -> bool: ...
    def create_scene_revision(self, scene_id: UUID, base_revision: int,
                              operations: list[dict[str, Any]], manifest: dict[str, Any]) -> int: ...


class MemoryRepository:
    def __init__(self) -> None:
        self.items: dict[UUID, dict[str, Any]] = {}
        self.feedback: dict[UUID, dict[str, Any]] = {}
        self.gps_traces: dict[UUID, dict[str, Any]] = {}
        self.layers: dict[tuple[UUID, str], dict[str, Any]] = {}
        self.twins: dict[UUID, dict[str, Any]] = {}
        self.scenes: dict[UUID, dict[str, Any]] = {}
        self.scene_revisions: dict[UUID, list[dict[str, Any]]] = {}
        self.lock = threading.Lock()

    def check(self) -> None:
        return None

    def create_analysis(self, request: AnalysisCreate) -> dict[str, Any]:
        analysis_id = uuid4()
        stamp = now()
        item = {
            "analysis_id": analysis_id,
            "request": request.model_dump(mode="json"),
            "status": AnalysisStatus.queued.value,
            "stage": "waiting_for_worker",
            "progress": 0,
            "created_at": stamp,
            "updated_at": stamp,
            "error": None,
            "result": None,
        }
        with self.lock:
            self.items[analysis_id] = item
        return deepcopy(item)

    def get_analysis(self, analysis_id: UUID) -> dict[str, Any] | None:
        with self.lock:
            item = self.items.get(analysis_id)
            return deepcopy(item) if item else None

    def claim_analysis(self) -> dict[str, Any] | None:
        with self.lock:
            queued = next(
                (item for item in self.items.values() if item["status"] == AnalysisStatus.queued.value),
                None,
            )
            if queued is None:
                return None
            queued["status"] = AnalysisStatus.acquiring.value
            queued["stage"] = "acquiring_sources"
            queued["progress"] = 5
            queued["updated_at"] = now()
            return deepcopy(queued)

    def update_analysis(self, analysis_id: UUID, **changes: Any) -> None:
        with self.lock:
            self.items[analysis_id].update(changes, updated_at=now())

    def save_feedback(self, feedback: dict[str, Any]) -> UUID:
        feedback_id = uuid4()
        with self.lock:
            self.feedback[feedback_id] = {**feedback, "feedback_id": feedback_id}
        return feedback_id

    def save_gps_trace(self, trace: dict[str, Any]) -> UUID:
        trace_id = uuid4()
        self.gps_traces[trace_id] = {**deepcopy(trace), "trace_id": trace_id, "revoked_at": None}
        return trace_id

    def list_gps_traces(self, analysis_id: UUID, target_id: str) -> list[dict[str, Any]]:
        return [deepcopy(item) for item in self.gps_traces.values()
                if item["analysis_id"] == analysis_id and item["target_id"] == target_id
                and item.get("revoked_at") is None]

    def revoke_gps_trace(self, trace_id: UUID) -> dict[str, Any] | None:
        item = self.gps_traces.get(trace_id)
        if item:
            item["revoked_at"] = now()
            return deepcopy(item)
        return None

    def save_layers(self, analysis_id: UUID, layers: dict[str, Any]) -> None:
        for name, payload in layers.items():
            self.layers[(analysis_id, name)] = deepcopy(payload)

    def get_layer(self, analysis_id: UUID, layer_name: str) -> dict[str, Any] | None:
        value = self.layers.get((analysis_id, layer_name))
        return deepcopy(value) if value else None

    def get_layers(self, analysis_id: UUID) -> dict[str, Any]:
        return {name: deepcopy(value) for (owner, name), value in self.layers.items()
                if owner == analysis_id}

    def create_twin(self, request: TwinCreate) -> dict[str, Any]:
        twin_id, stamp = uuid4(), now()
        item = {"twin_id": twin_id, "analysis_id": request.analysis_id,
                "request": request.model_dump(mode="json"), "status": "queued",
                "stage": "waiting_for_worker", "progress": 0, "created_at": stamp,
                "updated_at": stamp, "error": None, "result": None}
        with self.lock:
            self.twins[twin_id] = item
        return deepcopy(item)

    def get_twin(self, twin_id: UUID) -> dict[str, Any] | None:
        with self.lock:
            item = self.twins.get(twin_id)
            return deepcopy(item) if item else None

    def claim_twin(self) -> dict[str, Any] | None:
        with self.lock:
            item = next((value for value in self.twins.values() if value["status"] == "queued"), None)
            if item:
                item.update(status="acquiring", stage="resolving_route", progress=5, updated_at=now())
            return deepcopy(item) if item else None

    def update_twin(self, twin_id: UUID, **changes: Any) -> None:
        with self.lock:
            self.twins[twin_id].update(changes, updated_at=now())

    def create_scene(self, request: SceneCreate) -> dict[str, Any]:
        scene_id, stamp = uuid4(), now()
        view_token, edit_token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        item = {"scene_id": scene_id, "request": request.model_dump(mode="json"),
                "status": "queued", "stage": "waiting_for_worker", "progress": 0,
                "current_revision": 0, "created_at": stamp, "updated_at": stamp,
                "error": None, "result": None,
                "view_token_hash": token_hash(view_token), "edit_token_hash": token_hash(edit_token)}
        with self.lock:
            self.scenes[scene_id] = item
            self.scene_revisions[scene_id] = []
        return deepcopy(item) | {"view_token": view_token, "edit_token": edit_token}

    def get_scene(self, scene_id: UUID) -> dict[str, Any] | None:
        with self.lock:
            item = self.scenes.get(scene_id)
            return deepcopy(item) if item else None

    def claim_scene(self) -> dict[str, Any] | None:
        with self.lock:
            item = next((value for value in self.scenes.values() if value["status"] == "queued"), None)
            if item:
                item.update(status="acquiring", stage="sampling_observed_dem", progress=5,
                            updated_at=now())
            return deepcopy(item) if item else None

    def update_scene(self, scene_id: UUID, **changes: Any) -> None:
        with self.lock:
            self.scenes[scene_id].update(changes, updated_at=now())

    def authorize_scene(self, scene_id: UUID, token: str, edit: bool = False) -> bool:
        item = self.get_scene(scene_id)
        if not item or not token:
            return False
        expected = item["edit_token_hash"] if edit else item["view_token_hash"]
        return secrets.compare_digest(expected, token_hash(token)) or (
            not edit and secrets.compare_digest(item["edit_token_hash"], token_hash(token)))

    def create_scene_revision(self, scene_id: UUID, base_revision: int,
                              operations: list[dict[str, Any]], manifest: dict[str, Any]) -> int:
        with self.lock:
            item = self.scenes[scene_id]
            if item["current_revision"] != base_revision:
                raise ValueError("scene revision conflict")
            revision = base_revision + 1
            self.scene_revisions[scene_id].append({"revision": revision, "operations": operations,
                                                   "manifest": deepcopy(manifest), "created_at": now()})
            item.update(current_revision=revision,
                        result={**(item.get("result") or {}), "manifest": deepcopy(manifest)},
                        updated_at=now())
            return revision


class PostgresRepository:
    def __init__(self, database_url: str) -> None:
        self.pool = ConnectionPool(database_url, kwargs={"row_factory": dict_row})

    def check(self) -> None:
        with self.pool.connection(timeout=3) as connection:
            connection.execute("SELECT 1")

    def create_analysis(self, request: AnalysisCreate) -> dict[str, Any]:
        analysis_id = uuid4()
        with self.pool.connection() as connection:
            row = connection.execute(
                """
                INSERT INTO scale.analyses (id, request, status, stage, progress)
                VALUES (%s, %s::jsonb, 'queued', 'waiting_for_worker', 0)
                RETURNING id AS analysis_id, request, status, stage, progress,
                          created_at, updated_at, error, result
                """,
                (analysis_id, json.dumps(request.model_dump(mode="json"))),
            ).fetchone()
        return row

    def get_analysis(self, analysis_id: UUID) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            return connection.execute(
                """
                SELECT id AS analysis_id, request, status, stage, progress,
                       created_at, updated_at, error, result
                FROM scale.analyses WHERE id = %s
                """,
                (analysis_id,),
            ).fetchone()

    def claim_analysis(self) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            with connection.transaction():
                return connection.execute(
                    """
                    WITH candidate AS (
                      SELECT id FROM scale.analyses
                      WHERE status = 'queued' ORDER BY created_at
                      FOR UPDATE SKIP LOCKED LIMIT 1
                    )
                    UPDATE scale.analyses a
                    SET status = 'acquiring', stage = 'acquiring_sources',
                        progress = 5, updated_at = now()
                    FROM candidate WHERE a.id = candidate.id
                    RETURNING a.id AS analysis_id, a.request, a.status, a.stage,
                              a.progress, a.created_at, a.updated_at, a.error, a.result
                    """
                ).fetchone()

    def update_analysis(self, analysis_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result"}
        updates = {key: value for key, value in changes.items() if key in allowed}
        assignments, values = [], []
        for key, value in updates.items():
            if key in {"error", "result"}:
                assignments.append(f"{key} = %s::jsonb")
                values.append(json.dumps(value) if value is not None else None)
            else:
                assignments.append(f"{key} = %s")
                values.append(value)
        assignments.append("updated_at = now()")
        values.append(analysis_id)
        with self.pool.connection() as connection:
            connection.execute(
                f"UPDATE scale.analyses SET {', '.join(assignments)} WHERE id = %s",
                values,
            )

    def save_feedback(self, feedback: dict[str, Any]) -> UUID:
        feedback_id = uuid4()
        with self.pool.connection() as connection:
            connection.execute(
                """
                INSERT INTO scale.feedback
                  (id, analysis_id, segment_id, target_type, target_id, payload, visibility, observed_at)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                """,
                (
                    feedback_id,
                    feedback["analysis_id"],
                    feedback["segment_id"],
                    feedback["target_type"], feedback["target_id"],
                    json.dumps(feedback, default=str),
                    feedback["visibility"],
                    feedback["observed_at"],
                ),
            )
        return feedback_id

    def save_gps_trace(self, trace: dict[str, Any]) -> UUID:
        trace_id = uuid4()
        with self.pool.connection() as connection:
            connection.execute("""
                INSERT INTO scale.gps_traces
                  (id, analysis_id, target_type, target_id, geometry, observed_at, observer_id,
                   visibility, mean_distance_m, coverage, verification_state)
                VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s)
            """, (trace_id, trace["analysis_id"], trace["target_type"], trace["target_id"],
                  json.dumps(trace["geometry"]), trace["observed_at"], trace.get("observer_id"),
                  trace["visibility"], trace.get("mean_distance_m"), trace["coverage"],
                  trace["verification_state"]))
        return trace_id

    def list_gps_traces(self, analysis_id: UUID, target_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as connection:
            return connection.execute("""
                SELECT * FROM scale.gps_traces
                WHERE analysis_id=%s AND target_id=%s AND revoked_at IS NULL ORDER BY created_at
            """, (analysis_id, target_id)).fetchall()

    def revoke_gps_trace(self, trace_id: UUID) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            return connection.execute("""
                UPDATE scale.gps_traces SET revoked_at=now() WHERE id=%s AND revoked_at IS NULL
                RETURNING *
            """, (trace_id,)).fetchone()

    def save_layers(self, analysis_id: UUID, layers: dict[str, Any]) -> None:
        with self.pool.connection() as connection:
            for name, payload in layers.items():
                connection.execute("""
                    INSERT INTO scale.analysis_layers(analysis_id,layer_name,payload,feature_count)
                    VALUES (%s,%s,%s::jsonb,%s)
                    ON CONFLICT(analysis_id,layer_name) DO UPDATE
                    SET payload=excluded.payload,feature_count=excluded.feature_count,updated_at=now()
                """, (analysis_id, name, json.dumps(payload), len(payload.get("features", []))))

    def get_layer(self, analysis_id: UUID, layer_name: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            row = connection.execute("SELECT payload FROM scale.analysis_layers WHERE analysis_id=%s AND layer_name=%s",
                                     (analysis_id, layer_name)).fetchone()
        return row["payload"] if row else None

    def get_layers(self, analysis_id: UUID) -> dict[str, Any]:
        with self.pool.connection() as connection:
            rows = connection.execute("SELECT layer_name,payload FROM scale.analysis_layers WHERE analysis_id=%s",
                                      (analysis_id,)).fetchall()
        return {row["layer_name"]: row["payload"] for row in rows}

    def create_twin(self, request: TwinCreate) -> dict[str, Any]:
        twin_id = uuid4()
        with self.pool.connection() as connection:
            return connection.execute("""
                INSERT INTO scale.trip_twins(id,analysis_id,request,status,stage,progress)
                VALUES (%s,%s,%s::jsonb,'queued','waiting_for_worker',0)
                RETURNING id AS twin_id,analysis_id,request,status,stage,progress,
                          created_at,updated_at,error,result
            """, (twin_id, request.analysis_id,
                    json.dumps(request.model_dump(mode="json")))).fetchone()

    def get_twin(self, twin_id: UUID) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            return connection.execute("""
                SELECT id AS twin_id,analysis_id,request,status,stage,progress,
                       created_at,updated_at,error,result
                FROM scale.trip_twins WHERE id=%s
            """, (twin_id,)).fetchone()

    def claim_twin(self) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute("SELECT * FROM scale.claim_trip_twin()").fetchone()
                if row:
                    row["twin_id"] = row.pop("id")
                return row

    def update_twin(self, twin_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result"}
        updates = {key: value for key, value in changes.items() if key in allowed}
        assignments, values = [], []
        for key, value in updates.items():
            if key in {"error", "result"}:
                assignments.append(f"{key}=%s::jsonb")
                values.append(json.dumps(value) if value is not None else None)
            else:
                assignments.append(f"{key}=%s")
                values.append(value)
        assignments.append("updated_at=now()")
        values.append(twin_id)
        with self.pool.connection() as connection:
            connection.execute(f"UPDATE scale.trip_twins SET {', '.join(assignments)} WHERE id=%s", values)

    def create_scene(self, request: SceneCreate) -> dict[str, Any]:
        scene_id, view_token, edit_token = uuid4(), secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        with self.pool.connection() as connection:
            row = connection.execute("""
                INSERT INTO scale.site_scenes
                  (id,request,status,stage,progress,view_token_hash,edit_token_hash)
                VALUES (%s,%s::jsonb,'queued','waiting_for_worker',0,%s,%s)
                RETURNING id AS scene_id,request,status,stage,progress,current_revision,
                          created_at,updated_at,error,result,view_token_hash,edit_token_hash
            """, (scene_id, json.dumps(request.model_dump(mode="json")), token_hash(view_token),
                    token_hash(edit_token))).fetchone()
        return row | {"view_token": view_token, "edit_token": edit_token}

    def get_scene(self, scene_id: UUID) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            return connection.execute("""
                SELECT id AS scene_id,request,status,stage,progress,current_revision,
                       created_at,updated_at,error,result,view_token_hash,edit_token_hash
                FROM scale.site_scenes WHERE id=%s
            """, (scene_id,)).fetchone()

    def claim_scene(self) -> dict[str, Any] | None:
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute("SELECT * FROM scale.claim_site_scene()").fetchone()
                if row:
                    row["scene_id"] = row.pop("id")
                return row

    def update_scene(self, scene_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result", "current_revision"}
        updates = {key: value for key, value in changes.items() if key in allowed}
        assignments, values = [], []
        for key, value in updates.items():
            assignments.append(f"{key}=%s::jsonb" if key in {"error", "result"} else f"{key}=%s")
            values.append(json.dumps(value) if key in {"error", "result"} and value is not None else value)
        assignments.append("updated_at=now()")
        values.append(scene_id)
        with self.pool.connection() as connection:
            connection.execute(f"UPDATE scale.site_scenes SET {', '.join(assignments)} WHERE id=%s", values)

    def authorize_scene(self, scene_id: UUID, token: str, edit: bool = False) -> bool:
        item = self.get_scene(scene_id)
        if not item or not token:
            return False
        supplied = token_hash(token)
        return secrets.compare_digest(item["edit_token_hash" if edit else "view_token_hash"], supplied) or (
            not edit and secrets.compare_digest(item["edit_token_hash"], supplied))

    def create_scene_revision(self, scene_id: UUID, base_revision: int,
                              operations: list[dict[str, Any]], manifest: dict[str, Any]) -> int:
        with self.pool.connection() as connection:
            with connection.transaction():
                row = connection.execute(
                    "SELECT current_revision FROM scale.site_scenes WHERE id=%s FOR UPDATE", (scene_id,)
                ).fetchone()
                if not row or row["current_revision"] != base_revision:
                    raise ValueError("scene revision conflict")
                revision = base_revision + 1
                connection.execute("""
                    INSERT INTO scale.scene_revisions(scene_id,revision,operations,manifest)
                    VALUES (%s,%s,%s::jsonb,%s::jsonb)
                """, (scene_id, revision, json.dumps(operations), json.dumps(manifest)))
                connection.execute("""
                    UPDATE scale.site_scenes SET current_revision=%s,
                      result=jsonb_set(COALESCE(result,'{}'::jsonb),'{manifest}',%s::jsonb),updated_at=now()
                    WHERE id=%s
                """, (revision, json.dumps(manifest), scene_id))
                return revision


class PostgrestRepository:
    def __init__(self, base_url: str, jwt_secret: str, role: str) -> None:
        if not jwt_secret:
            raise ValueError("SCALE_POSTGREST_JWT_SECRET is required for PostgREST")
        self.base_url = base_url.rstrip("/")
        self.jwt_secret = jwt_secret.encode()
        self.role = role
        self.client = httpx.Client(timeout=30)

    def check(self) -> None:
        self.client.get(f"{self.base_url}/analyses", headers=self._headers(),
                        params={"select": "id", "limit": "1"}, timeout=3).raise_for_status()

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        attempts: int = 5,
        **kwargs: Any,
    ) -> httpx.Response:
        """Retry idempotent/upsert requests during brief gateway outages."""
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self.client.request(method, url, **kwargs)
                if response.status_code not in {429, 502, 503, 504}:
                    response.raise_for_status()
                    return response
                last_error = httpx.HTTPStatusError(
                    f"Transient PostgREST response {response.status_code}",
                    request=response.request,
                    response=response,
                )
            except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError,
                    httpx.TimeoutException) as error:
                last_error = error
            if attempt + 1 < attempts:
                time.sleep(min(2 ** attempt, 8))
        assert last_error is not None
        raise last_error

    def _token(self) -> str:
        def encode(value: dict[str, Any]) -> str:
            raw = json.dumps(value, separators=(",", ":")).encode()
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        header = encode({"alg": "HS256", "typ": "JWT"})
        payload = encode({"role": self.role, "exp": int(time.time()) + 300})
        signature = hmac.new(
            self.jwt_secret, f"{header}.{payload}".encode(), hashlib.sha256
        ).digest()
        encoded_signature = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
        return f"{header}.{payload}.{encoded_signature}"

    def _headers(self, prefer: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    @staticmethod
    def _normalize(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item["analysis_id"] = item.pop("id")
        return item

    def create_analysis(self, request: AnalysisCreate) -> dict[str, Any]:
        analysis_id = uuid4()
        response = self.client.post(
            f"{self.base_url}/analyses",
            headers=self._headers("return=representation"),
            json={
                "id": str(analysis_id),
                "request": request.model_dump(mode="json"),
                "status": AnalysisStatus.queued.value,
                "stage": "waiting_for_worker",
                "progress": 0,
            },
        )
        response.raise_for_status()
        return self._normalize(response.json()[0])

    def get_analysis(self, analysis_id: UUID) -> dict[str, Any] | None:
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/analyses",
            headers=self._headers(),
            params={"id": f"eq.{analysis_id}", "limit": "1"},
        )
        rows = response.json()
        return self._normalize(rows[0]) if rows else None

    def claim_analysis(self) -> dict[str, Any] | None:
        # PostgREST's SQL claim function historically only selected queued rows.
        # Recover leases left behind by a terminated worker before claiming work;
        # scene-level progress updates keep healthy long-running jobs fresh.
        cutoff = (now() - timedelta(minutes=15)).isoformat()
        recovery = self.client.patch(
            f"{self.base_url}/analyses",
            headers=self._headers(),
            params={
                "status": "in.(acquiring,processing,inferencing)",
                "updated_at": f"lt.{cutoff}",
            },
            json={
                "status": AnalysisStatus.queued.value,
                "stage": "recovering_interrupted_analysis",
                "updated_at": now().isoformat(),
            },
        )
        recovery.raise_for_status()
        response = self.client.post(
            f"{self.base_url}/rpc/claim_analysis",
            headers=self._headers(),
            json={},
        )
        response.raise_for_status()
        rows = response.json()
        return self._normalize(rows[0]) if rows else None

    def update_analysis(self, analysis_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result"}
        payload = {key: value for key, value in changes.items() if key in allowed}
        payload["updated_at"] = now().isoformat()
        self._request_with_retry(
            "PATCH",
            f"{self.base_url}/analyses",
            headers=self._headers(),
            params={"id": f"eq.{analysis_id}"},
            json=payload,
        )

    def save_feedback(self, feedback: dict[str, Any]) -> UUID:
        feedback_id = uuid4()
        response = self.client.post(
            f"{self.base_url}/feedback",
            headers=self._headers(),
            json={
                "id": str(feedback_id),
                "analysis_id": str(feedback["analysis_id"]),
                "segment_id": feedback["segment_id"],
                "target_type": feedback["target_type"],
                "target_id": feedback["target_id"],
                "payload": feedback,
                "visibility": feedback["visibility"],
                "observed_at": feedback["observed_at"],
            },
        )
        response.raise_for_status()
        return feedback_id

    def save_gps_trace(self, trace: dict[str, Any]) -> UUID:
        trace_id = uuid4()
        response = self.client.post(
            f"{self.base_url}/gps_traces", headers=self._headers(),
            json={**trace, "id": str(trace_id), "analysis_id": str(trace["analysis_id"]),
                  "observed_at": trace["observed_at"].isoformat()},
        )
        response.raise_for_status()
        return trace_id

    def list_gps_traces(self, analysis_id: UUID, target_id: str) -> list[dict[str, Any]]:
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/gps_traces", headers=self._headers(),
            params={"analysis_id": f"eq.{analysis_id}", "target_id": f"eq.{target_id}",
                    "revoked_at": "is.null", "order": "created_at.asc"},
        )
        return response.json()

    def revoke_gps_trace(self, trace_id: UUID) -> dict[str, Any] | None:
        response = self.client.patch(
            f"{self.base_url}/gps_traces", headers=self._headers("return=representation"),
            params={"id": f"eq.{trace_id}", "revoked_at": "is.null"},
            json={"revoked_at": now().isoformat()},
        )
        response.raise_for_status()
        rows = response.json()
        return rows[0] if rows else None

    def save_layers(self, analysis_id: UUID, layers: dict[str, Any]) -> None:
        for name, payload in layers.items():
            self._request_with_retry(
                "POST",
                f"{self.base_url}/analysis_layers",
                headers=self._headers("resolution=merge-duplicates"),
                params={"on_conflict": "analysis_id,layer_name"},
                json={"analysis_id": str(analysis_id), "layer_name": name, "payload": payload,
                      "feature_count": len(payload.get("features", [])),
                      "updated_at": now().isoformat()},
            )

    def get_layer(self, analysis_id: UUID, layer_name: str) -> dict[str, Any] | None:
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/analysis_layers", headers=self._headers(),
            params={"analysis_id": f"eq.{analysis_id}", "layer_name": f"eq.{layer_name}",
                    "select": "payload", "limit": "1"},
        )
        rows = response.json()
        return rows[0]["payload"] if rows else None

    def get_layers(self, analysis_id: UUID) -> dict[str, Any]:
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}/analysis_layers", headers=self._headers(),
            params={"analysis_id": f"eq.{analysis_id}", "select": "layer_name,payload"},
        )
        return {row["layer_name"]: row["payload"] for row in response.json()}

    def create_twin(self, request: TwinCreate) -> dict[str, Any]:
        twin_id = uuid4()
        response = self.client.post(f"{self.base_url}/trip_twins",
            headers=self._headers("return=representation"), json={
                "id": str(twin_id), "analysis_id": str(request.analysis_id),
                "request": request.model_dump(mode="json"), "status": "queued",
                "stage": "waiting_for_worker", "progress": 0})
        response.raise_for_status()
        row = response.json()[0]
        row["twin_id"] = row.pop("id")
        return row

    def get_twin(self, twin_id: UUID) -> dict[str, Any] | None:
        response = self._request_with_retry("GET", f"{self.base_url}/trip_twins",
            headers=self._headers(), params={"id": f"eq.{twin_id}", "limit": "1"})
        rows = response.json()
        if not rows:
            return None
        rows[0]["twin_id"] = rows[0].pop("id")
        return rows[0]

    def claim_twin(self) -> dict[str, Any] | None:
        response = self.client.post(f"{self.base_url}/rpc/claim_trip_twin",
                                    headers=self._headers(), json={})
        response.raise_for_status()
        rows = response.json()
        if not rows:
            return None
        rows[0]["twin_id"] = rows[0].pop("id")
        return rows[0]

    def update_twin(self, twin_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result"}
        payload = {key: value for key, value in changes.items() if key in allowed}
        payload["updated_at"] = now().isoformat()
        self._request_with_retry("PATCH", f"{self.base_url}/trip_twins",
            headers=self._headers(), params={"id": f"eq.{twin_id}"}, json=payload)

    def create_scene(self, request: SceneCreate) -> dict[str, Any]:
        scene_id, view_token, edit_token = uuid4(), secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        response = self.client.post(f"{self.base_url}/site_scenes",
            headers=self._headers("return=representation"), json={
                "id": str(scene_id), "request": request.model_dump(mode="json"), "status": "queued",
                "stage": "waiting_for_worker", "progress": 0,
                "view_token_hash": token_hash(view_token), "edit_token_hash": token_hash(edit_token)})
        response.raise_for_status()
        row = response.json()[0]
        row["scene_id"] = row.pop("id")
        return row | {"view_token": view_token, "edit_token": edit_token}

    def get_scene(self, scene_id: UUID) -> dict[str, Any] | None:
        response = self._request_with_retry("GET", f"{self.base_url}/site_scenes",
            headers=self._headers(), params={"id": f"eq.{scene_id}", "limit": "1"})
        rows = response.json()
        if not rows:
            return None
        rows[0]["scene_id"] = rows[0].pop("id")
        return rows[0]

    def claim_scene(self) -> dict[str, Any] | None:
        response = self.client.post(f"{self.base_url}/rpc/claim_site_scene",
                                    headers=self._headers(), json={})
        response.raise_for_status()
        rows = response.json()
        if not rows:
            return None
        rows[0]["scene_id"] = rows[0].pop("id")
        return rows[0]

    def update_scene(self, scene_id: UUID, **changes: Any) -> None:
        allowed = {"status", "stage", "progress", "error", "result", "current_revision"}
        payload = {key: value for key, value in changes.items() if key in allowed}
        payload["updated_at"] = now().isoformat()
        self._request_with_retry("PATCH", f"{self.base_url}/site_scenes",
            headers=self._headers(), params={"id": f"eq.{scene_id}"}, json=payload)

    def authorize_scene(self, scene_id: UUID, token: str, edit: bool = False) -> bool:
        item = self.get_scene(scene_id)
        if not item or not token:
            return False
        supplied = token_hash(token)
        return secrets.compare_digest(item["edit_token_hash" if edit else "view_token_hash"], supplied) or (
            not edit and secrets.compare_digest(item["edit_token_hash"], supplied))

    def create_scene_revision(self, scene_id: UUID, base_revision: int,
                              operations: list[dict[str, Any]], manifest: dict[str, Any]) -> int:
        # SQL function keeps the optimistic update and immutable revision insert atomic.
        response = self.client.post(f"{self.base_url}/rpc/apply_scene_revision",
            headers=self._headers(), json={"p_scene_id": str(scene_id),
                "p_base_revision": base_revision, "p_operations": operations,
                "p_manifest": manifest})
        if response.status_code == 409 or "scene revision conflict" in response.text:
            raise ValueError("scene revision conflict")
        response.raise_for_status()
        return int(response.json())


def create_repository(
    database_url: str, jwt_secret: str = "", role: str = "anysite_app_rw"
) -> Repository:
    if database_url == "memory://":
        return MemoryRepository()
    if database_url.startswith(("http://", "https://")):
        return PostgrestRepository(database_url, jwt_secret, role)
    return PostgresRepository(database_url)
