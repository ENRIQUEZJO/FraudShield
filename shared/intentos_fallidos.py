
"""
Control temporal de intentos fallidos de verificación biométrica.
Los contadores se mantienen en memoria durante la ejecución del servidor.
"""

import threading
import time

MAX_INTENTOS = 5
VENTANA_BLOQUEO = 15 * 60

_intentos = {}
_bloqueo = threading.Lock()


def registrar_fallo(user_id: int):
    """Registra un fallo y bloquea temporalmente al usuario al alcanzar el límite."""
    ahora = time.time()

    with _bloqueo:
        datos = _intentos.get(user_id)

        if datos is None or ahora - datos["inicio"] > VENTANA_BLOQUEO:
            datos = {
                "inicio": ahora,
                "cantidad": 0,
                "bloqueado_hasta": 0
            }

        if datos["bloqueado_hasta"] > ahora:
            _intentos[user_id] = datos
            return

        datos["cantidad"] += 1

        if datos["cantidad"] >= MAX_INTENTOS:
            datos["bloqueado_hasta"] = ahora + VENTANA_BLOQUEO

        _intentos[user_id] = datos


def esta_bloqueado(user_id: int) -> bool:
    """Indica si el usuario continúa bloqueado."""
    ahora = time.time()

    with _bloqueo:
        datos = _intentos.get(user_id)

        if not datos:
            return False

        if datos["bloqueado_hasta"] > ahora:
            return True

        if ahora - datos["inicio"] > VENTANA_BLOQUEO:
            _intentos.pop(user_id, None)

        return False


def limpiar(user_id: int):
    """Elimina los intentos después de una verificación aprobada."""
    with _bloqueo:
        _intentos.pop(user_id, None)
