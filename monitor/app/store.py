import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS service_state (
    slug TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    version TEXT,
    deployed_at TEXT,
    detail TEXT,
    checks TEXT,
    containers TEXT,
    latency_ms INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    consecutive_successes INTEGER NOT NULL DEFAULT 0,
    since TEXT NOT NULL,
    last_checked TEXT NOT NULL,
    alerted INTEGER NOT NULL DEFAULT 0,
    alerted_at TEXT
);

CREATE TABLE IF NOT EXISTS check_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_slug_time ON check_history (slug, checked_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    detail TEXT,
    notified INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_time ON events (occurred_at);

CREATE TABLE IF NOT EXISTS host_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nodo TEXT NOT NULL,
    medido_en TEXT NOT NULL,
    metricas TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_host_nodo_time ON host_history (nodo, medido_en);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _iso(momento: datetime) -> str:
    return momento.isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(valor: str) -> datetime | None:
    try:
        return datetime.fromisoformat(valor.replace("Z", "+00:00"))
    except ValueError:
        return None


class Store:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._agregar_columnas_faltantes()
        self._conn.commit()

    def _agregar_columnas_faltantes(self) -> None:
        existentes = {
            fila["name"]
            for fila in self._conn.execute("PRAGMA table_info(service_state)").fetchall()
        }
        for columna in ("node", "host"):
            if columna not in existentes:
                self._conn.execute(
                    f"ALTER TABLE service_state ADD COLUMN {columna} TEXT"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_state(self, slug: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM service_state WHERE slug = ?", (slug,)
            ).fetchone()
        if not row:
            return None
        state = dict(row)
        state["host"] = json.loads(state["host"]) if state.get("host") else {}
        return state

    def all_states(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM service_state ORDER BY slug"
            ).fetchall()
        states = []
        for row in rows:
            state = dict(row)
            state["checks"] = json.loads(state["checks"]) if state["checks"] else {}
            state["containers"] = json.loads(state["containers"]) if state["containers"] else []
            state["host"] = json.loads(state["host"]) if state.get("host") else {}
            state["alerted"] = bool(state["alerted"])
            states.append(state)
        return states

    def save_state(
        self,
        slug: str,
        label: str,
        status: str,
        version: str | None,
        deployed_at: str | None,
        detail: str | None,
        checks: dict[str, Any],
        containers: list[dict[str, Any]],
        latency_ms: int | None,
        consecutive_failures: int,
        consecutive_successes: int,
        since: str,
        alerted: bool,
        alerted_at: str | None,
        node: str | None = None,
        host: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO service_state (
                    slug, label, status, version, deployed_at, detail, checks, containers,
                    node, host, latency_ms, consecutive_failures, consecutive_successes,
                    since, last_checked, alerted, alerted_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET
                    label=excluded.label,
                    status=excluded.status,
                    version=excluded.version,
                    deployed_at=excluded.deployed_at,
                    detail=excluded.detail,
                    checks=excluded.checks,
                    containers=excluded.containers,
                    node=excluded.node,
                    host=excluded.host,
                    latency_ms=excluded.latency_ms,
                    consecutive_failures=excluded.consecutive_failures,
                    consecutive_successes=excluded.consecutive_successes,
                    since=excluded.since,
                    last_checked=excluded.last_checked,
                    alerted=excluded.alerted,
                    alerted_at=excluded.alerted_at
                """,
                (
                    slug, label, status, version, deployed_at, detail,
                    json.dumps(checks, ensure_ascii=False),
                    json.dumps(containers, ensure_ascii=False),
                    node, json.dumps(host or {}, ensure_ascii=False),
                    latency_ms, consecutive_failures, consecutive_successes, since,
                    _now(), int(alerted), alerted_at,
                ),
            )
            self._conn.commit()

    def drop_unknown(self, slugs: list[str]) -> list[str]:
        if not slugs:
            return []
        placeholders = ",".join("?" for _ in slugs)
        params = tuple(slugs)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT slug FROM service_state WHERE slug NOT IN ({placeholders})",
                params,
            ).fetchall()
            obsoletos = [row["slug"] for row in rows]
            for table in ("service_state", "check_history", "events"):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE slug NOT IN ({placeholders})", params
                )
            self._conn.commit()
        return obsoletos

    def record_check(
        self, slug: str, status: str, latency_ms: int | None, detail: str | None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO check_history (slug, checked_at, status, latency_ms, detail)"
                " VALUES (?,?,?,?,?)",
                (slug, _now(), status, latency_ms, detail),
            )
            self._conn.commit()

    def record_event(
        self,
        slug: str,
        kind: str,
        from_status: str | None,
        to_status: str | None,
        detail: str | None,
        notified: bool,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (slug, occurred_at, kind, from_status, to_status,"
                " detail, notified) VALUES (?,?,?,?,?,?,?)",
                (slug, _now(), kind, from_status, to_status, detail, int(notified)),
            )
            self._conn.commit()

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY occurred_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def history(self, slug: str, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT checked_at, status, latency_ms, detail FROM check_history"
                " WHERE slug = ? ORDER BY checked_at DESC LIMIT ?",
                (slug, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def guardar_host(
        self,
        nodo: str,
        metricas: dict[str, Any],
        cada_seg: int,
        medido_en: str | None = None,
    ) -> bool:
        """Guarda una muestra si ya paso el intervalo. Devuelve si la guardo."""
        metricas = {k: v for k, v in (metricas or {}).items() if k != "medido_en"}
        if not nodo or not metricas:
            return False

        if medido_en:
            with self._lock:
                repetida = self._conn.execute(
                    "SELECT 1 FROM host_history WHERE nodo = ? AND medido_en = ? LIMIT 1",
                    (nodo, medido_en),
                ).fetchone()
                if repetida:
                    return False
                self._conn.execute(
                    "INSERT INTO host_history (nodo, medido_en, metricas) VALUES (?,?,?)",
                    (nodo, medido_en, json.dumps(metricas, ensure_ascii=False)),
                )
                self._conn.commit()
            return True

        limite = (
            datetime.now(timezone.utc) - timedelta(seconds=cada_seg)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

        with self._lock:
            reciente = self._conn.execute(
                "SELECT 1 FROM host_history WHERE nodo = ? AND medido_en >= ? LIMIT 1",
                (nodo, limite),
            ).fetchone()
            if reciente:
                return False
            self._conn.execute(
                "INSERT INTO host_history (nodo, medido_en, metricas) VALUES (?,?,?)",
                (nodo, _now(), json.dumps(metricas, ensure_ascii=False)),
            )
            self._conn.commit()
        return True

    def historial_host(self, nodo: str, horas: int = 24) -> list[dict[str, Any]]:
        desde = (
            datetime.now(timezone.utc) - timedelta(hours=horas)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._lock:
            filas = self._conn.execute(
                "SELECT medido_en, metricas FROM host_history"
                " WHERE nodo = ? AND medido_en >= ? ORDER BY medido_en ASC",
                (nodo, desde),
            ).fetchall()

        muestras = []
        for fila in filas:
            try:
                metricas = json.loads(fila["metricas"])
            except json.JSONDecodeError:
                continue
            muestras.append({"medido_en": fila["medido_en"], **metricas})
        return muestras

    def uptime_tramos(
        self, slug: str, hours: int = 24, resolucion_seg: int = 60
    ) -> dict[str, Any]:
        paso = max(resolucion_seg, 1)
        ahora = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        celdas = max(hours * 3600 // paso, 1)
        desde = ahora - timedelta(seconds=celdas * paso)
        with self._lock:
            rows = self._conn.execute(
                "SELECT checked_at, status, detail FROM check_history"
                " WHERE slug = ? AND checked_at >= ? ORDER BY checked_at ASC",
                (slug, _iso(desde)),
            ).fetchall()

        rejilla: list[tuple[str, str | None] | None] = [None] * celdas
        for row in rows:
            momento = _parse_iso(row["checked_at"])
            if momento is None:
                continue
            indice = int((momento - desde).total_seconds()) // paso
            if 0 <= indice < celdas:
                rejilla[indice] = (row["status"], row["detail"])

        tramos: list[dict[str, Any]] = []
        for indice, celda in enumerate(rejilla):
            estado = celda[0] if celda else "sin_datos"
            detalle = celda[1] if celda else None
            if tramos and tramos[-1]["estado"] == estado:
                tramos[-1]["dur"] += 1
                if detalle and not tramos[-1]["detalle"]:
                    tramos[-1]["detalle"] = detalle
                continue
            tramos.append(
                {"min": indice, "dur": 1, "estado": estado, "detalle": detalle}
            )

        return {
            "desde": _iso(desde),
            "hasta": _iso(ahora),
            "resolucion_seg": paso,
            "celdas": celdas,
            "tramos": tramos,
        }

    def uptime_percent(self, slug: str, hours: int = 24) -> float | None:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS total,"
                " SUM(CASE WHEN status IN ('ok','degraded') THEN 1 ELSE 0 END) AS up"
                " FROM check_history WHERE slug = ? AND checked_at >= ?",
                (slug, cutoff),
            ).fetchone()
        if not row or not row["total"]:
            return None
        return round((row["up"] or 0) / row["total"] * 100, 2)

    def _set_meta(self, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            self._conn.commit()

    def _get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def start_deploy(self, timeout_seconds: int) -> str:
        until = (
            datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        self._set_meta("deploy_until", until)
        self._set_meta("deploy_started_at", _now())
        return until

    def end_deploy(self) -> None:
        self._set_meta("deploy_until", None)
        self._set_meta("deploy_started_at", None)

    def deploy_state(self) -> dict[str, Any]:
        until = self._get_meta("deploy_until")
        return {
            "active": bool(until) and _now() < until,
            "until": until,
            "started_at": self._get_meta("deploy_started_at"),
        }

    def prune(self, retention_days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM check_history WHERE checked_at < ?", (cutoff,)
            )
            self._conn.execute("DELETE FROM host_history WHERE medido_en < ?", (cutoff,))
            self._conn.execute("DELETE FROM events WHERE occurred_at < ?", (cutoff,))
            self._conn.commit()
            return cursor.rowcount
