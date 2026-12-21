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
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from modulo_biometria.auth import obtener_usuario_actual, obtener_usuario_o_api_key
from shared.rate_limiting import limiter, limite_dinamico
from modulo_biometria.services.face_engine import (
    get_encoding,               # convierte la foto en vivo en un embedding facial
    detectar_liveness_y_spoof,  # detecta si es una persona real o una foto/pantalla
    UMBRAL_SIMILITUD,
)
from shared.db import obtener_conexion, DB_DISPONIBLE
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
    cliente_id: int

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

def _usuario_pertenece_empresa(user_id: int, empresa_id: int) -> bool:
    """
    Comprueba que el usuario biométrico pertenezca a la empresa
    asociada a la API key que está realizando la operación.
    """
    if not DB_DISPONIBLE or not empresa_id:
        return False

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT 1
                FROM Usuarios
                WHERE Id = ? AND EmpresaId = ?
                """,
                (user_id, empresa_id),
            )
            return cursor.fetchone() is not None

    except Exception as e:
        print(f"[SEGURIDAD] No se pudo comprobar la empresa: {e}")
        return False

def _url_mapa(lat, lon):
    """Arma un link de Google Maps a partir de lat/lon, o None si falta alguno de los dos."""
    return f"https://www.google.com/maps?q={lat},{lon}" if lat is not None and lon is not None else None


def validar_cliente_biometrico(cliente_id: int, user_id: int, autenticacion: dict):
    """
    Verifica que el cliente esté vinculado al usuario biométrico
    correcto y que la empresa que llama tenga autorización.
    """
    if not DB_DISPONIBLE:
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
    if DB_DISPONIBLE:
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


def _guardar_en_db(user_id: int, data: TransferenciaCompletaRequest, resultado_final: dict) -> bool:
    """Intenta persistir el veredicto en SQL Server. Devuelve True/False
    según si tuvo éxito, para poder usar el respaldo en memoria."""
    if not DB_DISPONIBLE:
        return False
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO VerificacionesTransferencia
                (UsuarioId, Monto, CuentaDestino, Veredicto, MotivoPrincipal, Latitud, Longitud)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, data.monto, data.cuenta_destino,
                 resultado_final["veredicto"], resultado_final["motivo_principal"],
                 data.latitud, data.longitud),
            )
            conn.commit()
        return True
    except Exception as e:
        # El "with obtener_conexion()" ya hace rollback automático si algo falla.
        print(f"[shared/orquestador] No se pudo persistir en SQL Server: {e}")
        return False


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

    # Control de acceso — depende de QUIÉN está llamando:
    # - Un USUARIO humano (JWT) solo puede procesar transferencias de
    #   SÍ MISMO (o ser admin) — sin esto, cualquier usuario logueado
    #   podría mandar el user_id de otra persona junto con su propia
    #   foto, intentando procesar una transferencia atribuida a otra cuenta.
    # - Una API KEY (integración institucional servidor-a-servidor) NO
    #   se restringe contra un user_id específico — una sola
    #   integración legítimamente actúa en nombre de miles de clientes
    #   distintos de ese banco, así que no tendría sentido exigir que
    #   coincida con "la identidad de la API key".
    
    tipo_cliente = cliente.get("tipo")
    
    # Caso 1: usuario autenticado mediante JWT.
    if tipo_cliente == "usuario":
        user_id_token = cliente.get("user_id")
    rol = cliente.get("rol")

    # Un usuario normal solo puede operar sobre su propia identidad.
    if rol != "admin" and user_id_token != data.user_id:
        raise HTTPException(
            status_code=403,
            detail="No puedes procesar transferencias de otro usuario"
        )
        
    # Caso 2: integración autenticada mediante API key.
    elif tipo_cliente == "api_key":
        empresa_id = cliente.get("empresa_id")

    # Las API keys sin empresa asignada no pueden procesar transferencias.
    if empresa_id is None:
        raise HTTPException(
            status_code=403,
            detail="Esta API key no tiene una empresa autorizada"
        )

    # La empresa de la API key debe coincidir con la del usuario.
    if not _usuario_pertenece_empresa(data.user_id, int(empresa_id)):
        raise HTTPException(
            status_code=403,
            detail="La API key no está autorizada para operar con este usuario"
        )
    else:
        raise HTTPException(
        status_code=401,
        detail="Tipo de autenticación no válido"
        )
        validar_cliente_biometrico(
            cliente_id=data.cliente_id,
            user_id=data.user_id,
            autenticacion=cliente,
        )

    if identidad["resultado"] == "ERROR":
        raise HTTPException(status_code=400, detail=identidad["detalle"])

    riesgo = None
    if identidad["resultado"] != "FRAUDE":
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
            raise HTTPException(status_code=500, detail=f"Error en motor antifraude: {str(e)}")
    else:
        # Identidad ya rechazada: no se gasta cómputo evaluando la
        # transacción — se marca directamente como no evaluada.
        riesgo = {"status": "NO_EVALUADO", "alertar_usuario": True, "risk_score": None, "motivos": []}

    combinado = _combinar_veredictos(identidad, riesgo)

    resultado_final = {
        "veredicto": combinado["veredicto"],
        "motivo_principal": combinado["motivo_principal"],
        "identidad": identidad,
        "riesgo_transaccion": riesgo,
    }

    # Intenta guardar en SQL Server; si no se puede, se usa el respaldo
    # en memoria para que el historial del dashboard siga funcionando.

def _guardar_en_db(
    user_id: int,
    cliente_id: int,
    data: TransferenciaCompletaRequest,
    resultado_final: dict
) -> bool:
    """Guarda el resultado integrado de biometría y antifraude."""

    if not DB_DISPONIBLE:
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
async def historial(usuario=Depends(obtener_usuario_actual), user_id: int | None = None, limit: int = 50):
    """Historial de veredictos combinados, para el dashboard.
    Lee de SQL Server si hay conexión; si no, usa el respaldo en memoria."""

    # Control de acceso: si se pide el historial de un user_id específico
    # que no es el propio, solo un admin puede verlo. Si no se pasa
    # user_id (se pide "todo"), también se restringe a admins — un
    # usuario normal solo debería ver lo suyo.
    es_admin = usuario.get("rol") == "admin"
    if not es_admin:
        if user_id is not None and user_id != usuario.get("user_id"):
            raise HTTPException(status_code=403, detail="No autorizado para ver el historial de otro usuario")
        if user_id is None:
            user_id = usuario.get("user_id")  # un usuario normal sin filtro explícito solo ve lo suyo

    if DB_DISPONIBLE:
        try:
            with obtener_conexion() as (conn, cursor):
                # El "{where}" se arma dinámicamente: con filtro de usuario o sin él.
                query = """
                    SELECT TOP (?) UsuarioId, Monto, CuentaDestino, Veredicto,
                           MotivoPrincipal, FechaRegistro, Latitud, Longitud
                    FROM VerificacionesTransferencia
                    {where}
                    ORDER BY FechaRegistro DESC
                """.format(where="WHERE UsuarioId = ?" if user_id is not None else "")
                params = (limit, user_id) if user_id is not None else (limit,)
                cursor.execute(query, params)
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
                    }
                    for r in rows
                ]
        except Exception as e:
            print(f"[shared/orquestador] Error leyendo historial de SQL Server: {e}")
            # cae al respaldo en memoria abajo

    datos = _historial_memoria if user_id is None else [h for h in _historial_memoria if h["user_id"] == user_id]
    return datos[:limit]