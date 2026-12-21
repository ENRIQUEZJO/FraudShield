"""
shared/evidencia.py

Guarda la FOTO de los intentos de verificación RECHAZADOS (resultado
FRAUDE, y solo si se detectó un rostro), para que un administrador pueda
ver después quién estaba intentando realizar la operación.

QUÉ SE GUARDA (tabla EvidenciaIntentos): la foto tal como llegó, a qué
cuenta se intentaba entrar, la similitud medida, si el anti-spoofing la
consideró una persona real, de dónde vino (verificación o transferencia) y
la fecha. Con eso un humano puede distinguir, por ejemplo, entre otra
persona (similitud baja, rostro real) y una foto o pantalla de la víctima
(similitud alta, marcada como "no real").

CUIDADO CON ESTOS DATOS: son imágenes de rostros de personas que NO dieron
su permiso (quien intenta suplantar a otro) y también de usuarios legítimos
que fallaron por mala luz o por la cámara. Por eso:
  - solo los administradores pueden verlas (endpoints /admin/evidencia en
    modulo_biometria/router.py, protegidos con requerir_admin);
  - se BORRAN SOLAS pasados FRAUDSHIELD_DIAS_EVIDENCIA días (30 por defecto;
    0 = no se borran automáticamente);
  - un admin puede borrar una evidencia a mano;
  - se puede APAGAR por completo con FRAUDSHIELD_GUARDAR_EVIDENCIA=0.
Antes de usarlo con una institución real, consulta con un abogado y con la
institución su política de datos personales (en República Dominicana, la
Ley 172-13), y avisa a los usuarios que se guardan imágenes de los intentos
rechazados durante un tiempo limitado. Para producción con un banco, estas
fotos deberían además estar cifradas en reposo.

Guardar la evidencia NUNCA puede romper una verificación: si algo falla
(sin base de datos, foto demasiado grande...), se anota un aviso en la
consola y la verificación sigue su curso.

SE CONFIGURA CON VARIABLES DE ENTORNO (valores por defecto entre paréntesis):
  FRAUDSHIELD_GUARDAR_EVIDENCIA   (1)   "0" apaga el guardado de fotos
  FRAUDSHIELD_DIAS_EVIDENCIA      (30)  días que se conservan; 0 = sin borrado automático
"""
import base64
import os
import threading
import time

from shared.db import obtener_conexion, DB_DISPONIBLE

ACTIVA = os.getenv("FRAUDSHIELD_GUARDAR_EVIDENCIA", "1").strip() != "0"
DIAS_RETENCION = int(os.getenv("FRAUDSHIELD_DIAS_EVIDENCIA", "30"))

# Una captura normal (640x480) pesa 100-200 KB; por encima de esto algo raro pasa.
MAX_BYTES_FOTO = 2 * 1024 * 1024

# La limpieza de fotos viejas se hace "de paso" (al guardar o al listar), pero
# como mucho una vez por hora, para no consultar la base de datos de más.
INTERVALO_PURGA_SEGUNDOS = 3600
_ultima_purga = None
_lock = threading.Lock()


def _bytes_de_foto(frame_b64):
    """Convierte el base64 que manda el navegador ("data:image/jpeg;base64,...")
    en los bytes de la imagen. Devuelve None si no sirve o es demasiado grande."""
    if not frame_b64:
        return None
    datos = frame_b64.split(",", 1)[1] if frame_b64.startswith("data:") else frame_b64
    try:
        crudo = base64.b64decode(datos)
    except Exception:
        return None
    if not crudo or len(crudo) > MAX_BYTES_FOTO:
        return None
    return crudo


def guardar_intento(user_id, frame_b64, origen, similitud=None, es_real=None) -> bool:
    """Guarda la foto de un intento rechazado. Devuelve True si se guardó."""
    if not ACTIVA or not DB_DISPONIBLE:
        return False
    foto = _bytes_de_foto(frame_b64)
    if foto is None:
        return False
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO EvidenciaIntentos (UsuarioId, Origen, Similitud, EsReal, Foto)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    origen,
                    None if similitud is None else float(similitud),
                    None if es_real is None else int(bool(es_real)),
                    foto,
                ),
            )
            conn.commit()
    except Exception as e:
        print(f"⚠️ [evidencia] No se pudo guardar la foto del intento: {e}")
        return False
    purgar_si_toca()
    return True


def purgar_si_toca() -> int:
    """Borra las evidencias más antiguas que DIAS_RETENCION. Se ejecuta como
    mucho una vez por hora por proceso. Devuelve cuántas borró."""
    global _ultima_purga
    if DIAS_RETENCION <= 0 or not DB_DISPONIBLE:
        return 0
    ahora = time.monotonic()
    with _lock:
        if _ultima_purga is not None and ahora - _ultima_purga < INTERVALO_PURGA_SEGUNDOS:
            return 0
        _ultima_purga = ahora
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "DELETE FROM EvidenciaIntentos WHERE Fecha < DATEADD(DAY, ?, GETDATE())",
                (-DIAS_RETENCION,),
            )
            borradas = cursor.rowcount
            conn.commit()
        return max(borradas or 0, 0)
    except Exception as e:
        print(f"⚠️ [evidencia] No se pudo limpiar la evidencia antigua: {e}")
        return 0