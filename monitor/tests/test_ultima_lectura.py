import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import monitor
from app.api import _agrupar_por_nodo
from app.config import Config, Target
from app.probes import ProbeResult
from app.store import Store

HOST = {"cores": 8, "load_1m": 7.9, "memory_used_percent": 97.4}


def vivo(slug: str = "mapalab") -> ProbeResult:
    return ProbeResult(slug=slug, label=slug, status="ok", node="S2", host=dict(HOST))


def caido(slug: str = "mapalab") -> ProbeResult:
    return ProbeResult(slug=slug, label=slug, status="unreachable", node="S2")


def servicio(slug: str, carga: float, medido_en: str) -> dict:
    return {
        "slug": slug, "label": slug, "version": None, "uptime_24h": None,
        "node": "S2", "status": "down",
        "host": {"load_1m": carga, "medido_en": medido_en},
    }


class UltimaLecturaTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "test.db")
        self.config = Config(targets=[
            Target(slug="mapalab", label="mapalab", url="http://x/ontoy"),
            Target(slug="sextante", label="sextante", url="http://y/ontoy"),
        ])
        self.notifier = mock.MagicMock()
        self.reloj = datetime.now(timezone.utc) - timedelta(hours=1)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _ciclo(self, *resultados: ProbeResult) -> None:
        self.reloj += timedelta(seconds=60)
        with mock.patch.object(monitor, "probe_all", return_value=list(resultados)), \
                mock.patch("app.alerting._now", return_value=self.reloj):
            monitor.run_cycle(self.config, self.store, self.notifier)

    def test_el_host_sobrevive_a_la_caida_con_su_fecha(self) -> None:
        self._ciclo(vivo())
        medido_en = self.store.get_state("mapalab")["host"]["medido_en"]
        self._ciclo(caido())
        self._ciclo(caido())
        host = self.store.get_state("mapalab")["host"]
        self.assertEqual(host["memory_used_percent"], 97.4)
        self.assertEqual(host["medido_en"], medido_en)

    def test_la_ultima_lectura_entra_al_historial_aunque_no_toque_muestra(self) -> None:
        self._ciclo(vivo())
        self._ciclo(vivo())
        self.assertEqual(len(self.store.historial_host("S2")), 1)
        self._ciclo(caido())
        muestras = self.store.historial_host("S2")
        self.assertEqual(len(muestras), 2)
        self.assertEqual(muestras[-1]["memory_used_percent"], 97.4)

    def test_varios_servicios_del_nodo_no_duplican_la_lectura(self) -> None:
        self._ciclo(vivo("mapalab"), vivo("sextante"))
        self._ciclo(vivo("mapalab"), vivo("sextante"))
        self._ciclo(caido("mapalab"), caido("sextante"))
        self._ciclo(caido("mapalab"), caido("sextante"))
        self.assertEqual(len(self.store.historial_host("S2")), 2)

    def test_el_nodo_muestra_el_host_mas_reciente(self) -> None:
        servicios = [
            servicio("a", 1.0, "2026-12-18T10:00:00Z"),
            servicio("b", 9.0, "2026-12-18T10:05:00Z"),
            servicio("c", 2.0, "2026-12-18T09:00:00Z"),
        ]
        nodo = _agrupar_por_nodo(servicios)[0]
        self.assertEqual(nodo["host"]["load_1m"], 9.0)


if __name__ == "__main__":
    unittest.main()
