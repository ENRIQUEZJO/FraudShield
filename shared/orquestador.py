"""
shared/orquestador.py

Flujo integrado de transferencia: combina modulo_biometria (¿quién es
esta persona?) y modulo_antifraude (¿esta transacción es riesgosa?)
en una sola operación con un veredicto consolidado.

REGLA DE NEGOCIO (decisión de diseño, revisar con el banco más adelante):
1. Si la biometría da FRAUDE (deepfake o rostro no coincide), se
   rechaza de inmediato — no tiene sentido evaluar el riesgo de una
   transacción si no se pudo confirmar quién la está haciendo.
2. Si la biometría es APROBADO, se evalúa también el riesgo de la
   transacción con modulo_antifraude.
3. El veredicto final toma la señal MÁS restrictiva entre ambos
   motores (identidad y riesgo transaccional).
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, field_validator, model_validator
from modulo_biometria.auth import obtener_usuario_actual, obtener_usuario_o_api_key
from shared.rate_limiting import limiter, limite_dinamico
from modulo_biometria.services.face_engine import (
    get_encoding,               # convierte la foto en vivo en un embedding facial
    detectar_liveness_y_spoof,  # detecta si es una persona real o una foto/pantalla
    UMBRAL_SIMILITUD,
)
import shared.db as db
from shared.db import obtener_conexion
from shared import evidencia, intentos_fallidos
# Se reutilizan estas funciones ya definidas en modulo_biometria/router.py
# en vez de duplicar la lógica aquí — así, si algo cambia (ej. el bug de
# similitud que se corrigió), se corrige en un solo lugar.
from modulo_biometria.router import (
    decode_image,
    calcular_score,
    decidir_resultado,
    mejor_similitud_contra_perfil,
)

from modulo_antifraude.router import pipeline as antifraude_pipeline

router = APIRouter(tags=["transferencia"])

# Historial en memoria — respaldo cuando SQL Server no está disponible.
# Si `conn` existe, el historial real se guarda y se lee de la tabla
# VerificacionesTransferencia (database/schema_sqlserver.sql).
_historial_memoria: list[dict] = []
_MAX_HISTORIAL = 200



class TransferenciaCompletaRequest(BaseModel):
    """Datos para procesar una transferencia con biometría."""

    # Identidad biométrica
    frame: str
    user_id: int

    # Cliente real del módulo antifraude
    cliente_id: Optional[int] = None  # si no llega, se busca solo

    # Datos de la transferencia
    monto: float
    cuenta_destino: str
    llamada_activa: bool
    tiempo_desde_deposito_minutos: float
    datos_copiados: bool = False

    # Ubicación opcional
    latitud: Optional[float] = None
    longitud: Optional[float] = None


    @field_validator("cuenta_destino")
    @classmethod
    def validar_cuenta(cls, valor):
        if not valor or not valor.strip():
            raise ValueError("La cuenta destino es obligatoria")

        if any(ord(c) < 32 for c in valor):
            raise ValueError("La cuenta destino contiene caracteres inválidos")

        return valor

    @model_validator(mode="after")
    def validar_ubicacion(self):
        if (self.latitud is None) != (self.longitud is None):
            raise ValueError(
                "Debes enviar latitud y longitud juntas"
            )

        return self

def _url_mapa(lat, lon):
    """Arma un link de Google Maps a partir de lat/lon, o None si falta alguno de los dos."""
    return f"https://www.google.com/maps?q={lat},{lon}" if lat is not None and lon is not None else None


def _cliente_del_usuario(user_id: int, autenticacion: dict) -> int:
    """Devuelve el ClienteId del usuario; si aún no tiene, lo crea."""
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Base de datos no disponible")

    with obtener_conexion() as (conn, cursor):
        cursor.execute("SELECT Nombre, EmpresaId FROM Usuarios WHERE Id = ?", (user_id,))
        usuario = cursor.fetchone()

        # Solo el propio usuario, un admin o la API key de su empresa.
        permitido = (
            autenticacion.get("rol") == "admin"
            or (autenticacion.get("tipo") == "usuario" and autenticacion.get("user_id") == user_id)
            or (
                autenticacion.get("tipo") == "api_key"
                and usuario is not None
                and usuario[1] is not None
                and autenticacion.get("empresa_id") == usuario[1]
            )
        )
        if not permitido:
            raise HTTPException(status_code=403, detail="Usuario no autorizado")
        if usuario is None:
            raise HTTPException(status_code=404, detail="Usuario no encontrado")

        cursor.execute(
            "SELECT TOP (1) ClienteId FROM Clientes WHERE UsuarioId = ? ORDER BY ClienteId",
            (user_id,),
        )
        fila = cursor.fetchone()
        if fila:
            return fila[0]

        if usuario[1] is None:
            raise HTTPException(
                status_code=403,
                detail="Tu cuenta no tiene empresa asignada. Pide a un administrador que te asigne una.",
            )

        cursor.execute(
            "INSERT INTO Clientes (Nombre, EmpresaId, UsuarioId) OUTPUT INSERTED.ClienteId VALUES (?, ?, ?)",
            (usuario[0] or "Sin nombre", usuario[1], user_id),
        )
        nuevo_id = cursor.fetchone()[0]
        conn.commit()
        return nuevo_id


def validar_cliente_biometrico(cliente_id: int, user_id: int, autenticacion: dict):
    """
    Verifica que el cliente esté vinculado al usuario biométrico
    correcto y que la empresa que llama tenga autorización.
    """
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Base de datos no disponible")

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            """
            SELECT
                C.EmpresaId,
                C.UsuarioId,
                E.RequiereBiometria,
                U.EmpresaId,
                (SELECT COUNT(DISTINCT PF.Gesto)
                 FROM PerfilesFaciales PF
                 WHERE PF.UsuarioId = U.Id)
            FROM Clientes C
            LEFT JOIN Empresas E ON E.EmpresaId = C.EmpresaId
            LEFT JOIN Usuarios U ON U.Id = C.UsuarioId
            WHERE C.ClienteId = ?
            """,
            (cliente_id,),
        )

        fila = cursor.fetchone()

        if not fila:
            raise HTTPException(status_code=404, detail="Cliente antifraude no encontrado")

        empresa_id, usuario_vinculado, requiere_biometria, empresa_usuario, cantidad_angulos = fila

        # El orquestador siempre exige un vínculo biométrico.
        # Para empresas opcionales que no quieran biometría, se utiliza /evaluar.
        if usuario_vinculado is None:
            raise HTTPException(
                status_code=403,
                detail="Este cliente no tiene un usuario biométrico vinculado"
            )

        if usuario_vinculado != user_id:
            raise HTTPException(
                status_code=403,
                detail="El usuario biométrico no corresponde a este cliente"
            )

        if empresa_id is None or empresa_usuario != empresa_id:
            raise HTTPException(
                status_code=403,
                detail="El usuario y el cliente no pertenecen a la misma empresa"
            )

        if cantidad_angulos != 4:
            raise HTTPException(
                status_code=403,
                detail="El usuario no tiene un perfil biométrico completo"
            )

        if autenticacion.get("tipo") == "api_key":
            if autenticacion.get("empresa_id") != empresa_id:
                raise HTTPException(
                    status_code=403,
                    detail="La API key no está autorizada para esta empresa"
                )

        elif autenticacion.get("tipo") == "usuario":
            if (
                autenticacion.get("user_id") != user_id
                and autenticacion.get("rol") != "admin"
            ):
                raise HTTPException(status_code=403, detail="Usuario no autorizado")

        else:
            raise HTTPException(status_code=401, detail="Autenticación no válida")


def _verificar_identidad(frame_b64: str, user_id: int) -> dict:
    """Reutiliza la misma lógica que modulo_biometria/router.py::verificar,
    pero como función interna (sin depender de la request HTTP)."""
    frame = decode_image(frame_b64)
    if frame is None:
        return {"resultado": "ERROR", "detalle": "Imagen inválida"}

    encoding = get_encoding(frame)
    es_real, confianza_antispoof = detectar_liveness_y_spoof(frame)

    if encoding is None:
        return {"resultado": "FRAUDE", "detalle": "No se detectó rostro"}

    similitud = 0.0
    if db.DB_DISPONIBLE:
        similitud, _ = mejor_similitud_contra_perfil(user_id, encoding)

    score = calcular_score(similitud, es_real, confianza_antispoof)
    resultado = decidir_resultado(similitud, es_real)

    return {
        "resultado": resultado,
        "score": score,
        "coincidencia": similitud >= UMBRAL_SIMILITUD,
        "similitud": round(similitud, 3),
        "deepfake": not es_real,
        "confianza_antispoof": round(confianza_antispoof, 3),
    }


def _combinar_veredictos(identidad: dict, riesgo: dict) -> dict:
    """Aplica la regla de 'la señal más restrictiva gana'."""
    id_resultado = identidad["resultado"]
    riesgo_alerta = riesgo["alertar_usuario"]

    if id_resultado == "FRAUDE":
        # La identidad no se pudo confirmar — no importa qué tan limpia
        # sea la transacción, se rechaza igual.
        veredicto = "RECHAZADA"
        motivo_principal = "Identidad no verificada (posible deepfake o rostro no coincide)"
    elif riesgo_alerta:
        # Identidad OK, pero la transacción en sí es riesgosa.
        veredicto = "RECHAZADA"
        motivo_principal = "Transacción bloqueada por riesgo de fraude"
    elif id_resultado == "REVISION_MANUAL" or riesgo["status"] != "APROBADA":
        # Ninguno de los dos motores dio un "rechazo" claro, pero
        # tampoco los dos dieron luz verde total — se manda a que un
        # humano lo revise, en vez de aprobar o rechazar automáticamente.
        veredicto = "REVISION_MANUAL"
        motivo_principal = "Identidad o transacción requieren revisión manual"
    else:
        # Ambos motores dieron el visto bueno: se aprueba.
        veredicto = "APROBADA"
        motivo_principal = "Identidad verificada y transacción sin señales de riesgo"

    return {"veredicto": veredicto, "motivo_principal": motivo_principal}


@router.post("/procesar")
@limiter.limit(limite_dinamico)  # el flujo más "pesado" (foto + IA + riesgo) — cuota por institución/usuario
async def procesar_transferencia(
    request: Request,
    data: TransferenciaCompletaRequest,
    cliente=Depends(obtener_usuario_o_api_key),
):
    """Punto de entrada único: recibe foto + datos de la transferencia,
    verifica identidad, evalúa riesgo, y devuelve un veredicto único.

    Acepta autenticación por JWT (un usuario humano logueado en la app
    de FraudShield) O por API key (un banco/institución integrado
    llamando desde su propio backend — ver docs/GUIA_INTEGRACION.md)."""

    if data.cliente_id is None:
        data.cliente_id = _cliente_del_usuario(data.user_id, cliente)

    # 1. ¿Quien llama puede operar sobre este cliente y este usuario?
    #    Cubre usuario, admin y API key. Lanza 401/403/404/503 si no.
    validar_cliente_biometrico(
        cliente_id=data.cliente_id,
        user_id=data.user_id,
        autenticacion=cliente,
    )

    # 2. ¿El usuario está bloqueado por intentos fallidos?
    if intentos_fallidos.esta_bloqueado(data.user_id):
        raise HTTPException(
            status_code=429,
            detail="Demasiados intentos fallidos. Espera 15 minutos.",
        )

    # 3. Verificar el rostro.
    identidad = _verificar_identidad(data.frame, data.user_id)

    if identidad["resultado"] == "ERROR":
        raise HTTPException(status_code=400, detail=identidad["detalle"])

    if identidad["resultado"] == "APROBADO":
        intentos_fallidos.limpiar(data.user_id)

        # 4. Evaluar el riesgo, solo si el rostro pasó.
        try:
            riesgo = antifraude_pipeline.procesar_evaluacion({
                "cliente_id": data.cliente_id,
                "monto": data.monto,
                "cuenta_destino": data.cuenta_destino,
                "llamada_activa": data.llamada_activa,
                "tiempo_desde_deposito_minutos": data.tiempo_desde_deposito_minutos,
                "datos_copiados": data.datos_copiados,
            })
        except Exception as e:
            print(f"[shared/orquestador] Error en motor antifraude: {e}")
            raise HTTPException(status_code=500, detail="Error en el motor antifraude")
    else:
        intentos_fallidos.registrar_fallo(data.user_id)
        evidencia.guardar_intento(
            data.user_id, data.frame, "transferencia",
            identidad.get("similitud"),
            None if "deepfake" not in identidad else not identidad["deepfake"],
        )
        riesgo = {"status": "NO_EVALUADO", "alertar_usuario": True, "risk_score": None, "motivos": []}

    # 5. Combinar, guardar y devolver.
    resultado_final = {
        **_combinar_veredictos(identidad, riesgo),
        "identidad": identidad,
        "riesgo_transaccion": riesgo,
    }

    if not _guardar_en_db(data.user_id, data.cliente_id, data, resultado_final):
        _historial_memoria.insert(0, {
            "user_id": data.user_id,
            "cliente_id": data.cliente_id,
            "monto": data.monto,
            "cuenta_destino": data.cuenta_destino,
            "veredicto": resultado_final["veredicto"],
            "motivo_principal": resultado_final["motivo_principal"],
            "latitud": data.latitud,
            "longitud": data.longitud,
            "mapa_url": _url_mapa(data.latitud, data.longitud),
            "fecha": datetime.now(timezone.utc).isoformat(),
        })
        del _historial_memoria[_MAX_HISTORIAL:]

    return resultado_final


def _guardar_en_db(
    user_id: int,
    cliente_id: int,
    data: TransferenciaCompletaRequest,
    resultado_final: dict
) -> bool:
    """Guarda el resultado integrado de biometría y antifraude."""

    if not db.DB_DISPONIBLE:
        return False

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO VerificacionesTransferencia
                (
                    UsuarioId,
                    ClienteId,
                    Monto,
                    CuentaDestino,
                    Veredicto,
                    MotivoPrincipal,
                    Latitud,
                    Longitud
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    cliente_id,
                    data.monto,
                    data.cuenta_destino,
                    resultado_final["veredicto"],
                    resultado_final["motivo_principal"],
                    data.latitud,
                    data.longitud,
                ),
            )
            conn.commit()

        return True

    except Exception as e:
        print(f"[shared/orquestador] Error guardando transferencia: {e}")
        return False




@router.get("/historial")
async def historial(
    usuario=Depends(obtener_usuario_actual),
    user_id: int | None = None,
    limit: int = 50
):
    """
    Historial de transferencias integradas.

    admin:
        Historial global.

    admin_empresa:
        Historial completo de su institución.

    usuario normal:
        Historial de sus propias operaciones.
    """

    if limit < 1 or limit > 200:
        raise HTTPException(
            status_code=400,
            detail="El límite debe estar entre 1 y 200"
        )

    if not db.DB_DISPONIBLE:
        raise HTTPException(
            status_code=503,
            detail="Base de datos no disponible para consultar el historial"
        )

    rol = usuario.get("rol")
    usuario_actual_id = usuario.get("user_id")
    empresa_id = usuario.get("empresa_id")

    condiciones = []
    parametros = [limit]

    if rol == "admin":
        # Administrador global: no necesita filtro institucional.
        pass

    elif rol == "admin_empresa":

        if empresa_id is None:
            raise HTTPException(
                status_code=403,
                detail="El administrador no tiene una institución asignada"
            )

        condiciones.append("C.EmpresaId = ?")
        parametros.append(empresa_id)

        # Permite filtrar por un usuario de su propia institución.
        if user_id is not None:
            condiciones.append("V.UsuarioId = ?")
            parametros.append(user_id)

    else:
        # Usuario normal: nunca puede consultar a otro usuario.
        if usuario_actual_id is None:
            raise HTTPException(
                status_code=401,
                detail="Usuario no identificado"
            )

        if user_id is not None and user_id != usuario_actual_id:
            raise HTTPException(
                status_code=403,
                detail="No puedes consultar el historial de otro usuario"
            )

        condiciones.append("V.UsuarioId = ?")
        parametros.append(usuario_actual_id)

    where = (
        "WHERE " + " AND ".join(condiciones)
        if condiciones else ""
    )

    try:
        with obtener_conexion() as (conn, cursor):

            query = f"""
                SELECT TOP (?)
                    V.UsuarioId,
                    V.Monto,
                    V.CuentaDestino,
                    V.Veredicto,
                    V.MotivoPrincipal,
                    V.FechaRegistro,
                    V.Latitud,
                    V.Longitud,
                    V.ClienteId
                FROM VerificacionesTransferencia V
                INNER JOIN Clientes C
                    ON C.ClienteId = V.ClienteId
                {where}
                ORDER BY V.FechaRegistro DESC
            """

            cursor.execute(query, tuple(parametros))
            rows = cursor.fetchall()

            return [
                {
                    "user_id": r[0],
                    "monto": float(r[1]),
                    "cuenta_destino": r[2],
                    "veredicto": r[3],
                    "motivo_principal": r[4],
                    "fecha": r[5].isoformat() if r[5] else None,
                    "latitud": float(r[6]) if r[6] is not None else None,
                    "longitud": float(r[7]) if r[7] is not None else None,
                    "mapa_url": _url_mapa(r[6], r[7]),
                    "cliente_id": r[8],
                }
                for r in rows
            ]

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"[shared/orquestador] Error leyendo historial: {e}"
        )

        raise HTTPException(
            status_code=500,
            detail="No se pudo consultar el historial de transferencias"
        )
