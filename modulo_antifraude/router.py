"""
modulo_antifraude/router.py

Adaptado del app.py original de sistema-antifraude.
Antes era una FastAPI() independiente; ahora es un APIRouter que
se monta dentro del backend unificado (ver main.py).
"""
import json  # para guardar/leer la lista de "motivos" de alerta como texto en la base de datos
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from modulo_antifraude.core.pipeline import FraudPipeline
import shared.db as db
from shared.db import obtener_conexion
from shared.rate_limiting import limiter, limite_dinamico
# obtener_usuario_o_api_key: acepta CUALQUIERA de los dos — un usuario
# logueado en la app (JWT) O una API key de una institución integrada.
# El endpoint de evaluación de riesgo (/evaluar) es exactamente el tipo
# de endpoint que un sistema externo de un banco afiliado necesitaría
# llamar directamente, sin pasar por el login de un usuario humano.
from modulo_biometria.auth import requerir_admin, obtener_usuario_o_api_key, obtener_usuario_actual


router = APIRouter(tags=["antifraude"])

# El pipeline se instancia UNA sola vez al importar el módulo.
# Importante: el modelo de ML (IsolationForest) se entrena en el
# constructor, así que si lo instanciáramos dentro del endpoint,
# se reentrenaría en CADA petición. El pipeline internamente reentrena
# el modelo de ML y refresca el grafo con datos REALES de forma
# periódica (ver ai_models/model.py y ai_models/graph_analyzer.py).
pipeline = FraudPipeline()

# Historial en memoria — se usa como RESPALDO cuando SQL Server no está
# disponible (por ejemplo, en este entorno de desarrollo). Si
# DB_DISPONIBLE es True, el historial real se guarda y se lee de la
# tabla Transferencias (database/schema_sqlserver.sql).
_historial_memoria: list[dict] = []
_MAX_HISTORIAL = 200  # tope de cuántas evaluaciones se guardan en memoria, para no crecer sin límite


class TransferenciaRequest(BaseModel):
    """Datos validados para evaluar una transferencia."""

    model_config = ConfigDict(
        allow_inf_nan=False,
        str_strip_whitespace=True
    )

    cliente_id: int = Field(gt=0)

    monto: float = Field(
        gt=0,
        le=9_999_999_999.99
    )

    cuenta_destino: str = Field(
        min_length=3,
        max_length=50
    )

    llamada_activa: bool

    tiempo_desde_deposito_minutos: float = Field(
        ge=0,
        le=9999.99
    )

    datos_copiados: bool = False

    latitud: Optional[float] = Field(
        default=None,
        ge=-90,
        le=90
    )

    longitud: Optional[float] = Field(
        default=None,
        ge=-180,
        le=180
    )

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


def _guardar_en_db(data: TransferenciaRequest, respuesta: dict) -> bool:
    """Intenta persistir la evaluación en SQL Server. Devuelve True si
    tuvo éxito, False si no hay conexión o falló (para usar el
    respaldo en memoria)."""
    if not db.DB_DISPONIBLE:
        return False  # sin conexión a la base de datos, ni lo intentamos
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO Transferencias
                (ClienteId, Monto, CuentaDestino, TiempoDesdeDepositoMinutos,
                 LlamadaActiva, DatosCopiados, RiskScore, EstadoTransaccion, Motivos,
                 Latitud, Longitud)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.cliente_id, data.monto, data.cuenta_destino,
                    data.tiempo_desde_deposito_minutos, int(data.llamada_activa),  # SQL Server usa 0/1, no True/False
                    int(data.datos_copiados), respuesta["risk_score"],
                    respuesta["status"], json.dumps(respuesta["motivos"]),  # la lista de motivos se guarda como texto JSON
                    data.latitud, data.longitud,
                ),
            )
            conn.commit()  # sin esto, el INSERT no queda guardado de verdad
        return True
    except Exception as e:
        # El trigger de "vaciado rápido en cuenta dormida" puede abortar
        # el INSERT a propósito (ver database/schema_sqlserver.sql) — en
        # ese caso el rechazo YA está reflejado en `respuesta`, así que
        # no es un error real, solo no queda esta fila en la tabla. El
        # "with obtener_conexion()" ya hace rollback automático.
        print(f"[modulo_antifraude] No se pudo persistir en SQL Server: {e}")
        return False



def validar_cliente_para_evaluacion(cliente_id: int, autenticacion: dict):
    """
    Autoriza la evaluación según la propiedad del cliente
    y la institución a la que pertenece.

    admin:
        Puede acceder globalmente.

    admin_empresa:
        Puede acceder a los clientes de su institución.

    usuario normal:
        Solo puede acceder a sus propios clientes.

    api_key:
        Solo puede acceder a clientes de su institución.
    """

    if not db.DB_DISPONIBLE:
        raise HTTPException(
            status_code=503,
            detail="Base de datos no disponible"
        )

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            """
            SELECT
                C.EmpresaId,
                E.RequiereBiometria,
                C.UsuarioId
            FROM Clientes C
            LEFT JOIN Empresas E
                ON E.EmpresaId = C.EmpresaId
            WHERE C.ClienteId = ?
            """,
            (cliente_id,)
        )

        fila = cursor.fetchone()

        if not fila:
            raise HTTPException(
                status_code=404,
                detail="Cliente no encontrado"
            )

        empresa_cliente = fila[0]
        requiere_biometria = (
            bool(fila[1]) if fila[1] is not None else False
        )
        propietario_cliente = fila[2]

        tipo = autenticacion.get("tipo")

        # La institución exige verificación biométrica.
        if requiere_biometria:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Esta empresa exige biometría. "
                    "Utiliza el endpoint "
                    "/api/v1/transferencia/procesar."
                )
            )

        # Integración institucional mediante API Key.
        if tipo == "api_key":

            if (
                empresa_cliente is None
                or autenticacion.get("empresa_id") != empresa_cliente
            ):
                raise HTTPException(
                    status_code=403,
                    detail="La API Key no está autorizada para esta institución"
                )

            return True

        # Autenticación mediante usuario.
        if tipo != "usuario":
            raise HTTPException(
                status_code=401,
                detail="Autenticación no válida"
            )

        rol = autenticacion.get("rol")

        # Administrador general.
        if rol == "admin":
            return True

        empresa_usuario = autenticacion.get("empresa_id")
        user_id = autenticacion.get("user_id")

        # Debe existir una institución asignada.
        if empresa_usuario is None or empresa_cliente != empresa_usuario:
            raise HTTPException(
                status_code=403,
                detail="No tienes acceso a clientes de otra institución"
            )

        # Administrador de empresa: cualquier cliente de su institución.
        if rol == "admin_empresa":
            return True

        # Usuario normal: además debe ser propietario del cliente.
        if propietario_cliente != user_id:
            raise HTTPException(
                status_code=403,
                detail="Solo puedes operar con tus propios clientes"
            )

        return True



@router.post("/evaluar")
@limiter.limit(limite_dinamico)  # cada institución (API key) tiene su propia cuota de peticiones/segundo — ver shared/rate_limiting.py
def evaluar_transferencia(request: Request, data: TransferenciaRequest, cliente=Depends(obtener_usuario_o_api_key)):
    """Evalúa el riesgo de fraude de una transacción y guarda el
    resultado. Acepta autenticación por JWT (usuario de la app) o por
    API key (sistema externo de un banco/institución integrada)."""
    validar_cliente_para_evaluacion(data.cliente_id, cliente)
    try:
        # el pipeline de scoring no necesita lat/lon — se excluyen del dict
        # que se le pasa (esas dos claves solo interesan para el historial)
        datos_pipeline = data.model_dump(exclude={"latitud", "longitud"})
        resultado = pipeline.procesar_evaluacion(datos_pipeline)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error en el motor de decisiones: {str(e)}")

    respuesta = {
        "status": resultado["status"],
        "fraude_detectado": resultado["alertar_usuario"],
        "risk_score": resultado["risk_score"],
        "alertar_usuario": resultado["alertar_usuario"],
        "motivos": resultado["motivos"],
        "mensaje": (
            "Transferencia bloqueada preventivamente por patrones de fraude por triangulación."
            if resultado["alertar_usuario"]
            else "Transferencia procesada con éxito."
        ),
        "metadata": resultado["metadata"]
    }

    # Intenta guardar en SQL Server; si no se puede, usa el respaldo en
    # memoria para que el historial del dashboard siga teniendo datos.
    guardado = _guardar_en_db(data, respuesta)
    if not guardado:
        _historial_memoria.insert(0, {  # insert(0, ...) = lo más nuevo queda primero en la lista
            "cliente_id": data.cliente_id,
            "monto": data.monto,
            "cuenta_destino": data.cuenta_destino,
            "latitud": data.latitud,
            "longitud": data.longitud,
            "mapa_url": _url_mapa(data.latitud, data.longitud),
            **respuesta,  # incorpora todas las claves de "respuesta" (status, risk_score, etc.)
            "fecha": datetime.now(timezone.utc).isoformat(),
        })
        del _historial_memoria[_MAX_HISTORIAL:]  # recorta la lista si ya pasó los 200 elementos

    return respuesta



@router.get("/historial")
def historial(
    cliente_id: int | None = None,
    limit: int = 50,
    usuario=Depends(obtener_usuario_actual)
):
    """
    Historial de evaluaciones antifraude.

    admin:
        Consulta todas las instituciones.

    admin_empresa:
        Consulta los clientes y operaciones de su institución.

    usuario normal:
        Consulta únicamente las operaciones de sus clientes.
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
    user_id = usuario.get("user_id")
    empresa_id = usuario.get("empresa_id")

    condiciones = []
    parametros = [limit]

    if rol == "admin":
        # Administrador general: sin filtro institucional.
        pass

    elif rol == "admin_empresa":

        if empresa_id is None:
            raise HTTPException(
                status_code=403,
                detail="El administrador no tiene una institución asignada"
            )

        condiciones.append("C.EmpresaId = ?")
        parametros.append(empresa_id)

    else:
        # Usuario normal: solo operaciones de sus propios clientes.
        if user_id is None:
            raise HTTPException(
                status_code=401,
                detail="Usuario no identificado"
            )

        condiciones.append("C.UsuarioId = ?")
        parametros.append(user_id)

    # Filtro adicional opcional por cliente.
    if cliente_id is not None:
        condiciones.append("T.ClienteId = ?")
        parametros.append(cliente_id)

    where = (
        "WHERE " + " AND ".join(condiciones)
        if condiciones else ""
    )

    try:
        with obtener_conexion() as (conn, cursor):

            query = f"""
                SELECT TOP (?)
                    T.ClienteId,
                    T.Monto,
                    T.CuentaDestino,
                    T.RiskScore,
                    T.EstadoTransaccion,
                    T.Motivos,
                    T.FechaRegistro,
                    T.Latitud,
                    T.Longitud
                FROM Transferencias T
                INNER JOIN Clientes C
                    ON C.ClienteId = T.ClienteId
                {where}
                ORDER BY T.FechaRegistro DESC
            """

            cursor.execute(query, tuple(parametros))
            rows = cursor.fetchall()

            return [
                {
                    "cliente_id": r[0],
                    "monto": float(r[1]),
                    "cuenta_destino": r[2],
                    "risk_score": r[3],
                    "status": r[4],
                    "motivos": json.loads(r[5]) if r[5] else [],
                    "fecha": r[6].isoformat() if r[6] else None,
                    "latitud": float(r[7]) if r[7] is not None else None,
                    "longitud": float(r[8]) if r[8] is not None else None,
                    "mapa_url": _url_mapa(r[7], r[8]),
                }
                for r in rows
            ]

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"[modulo_antifraude] Error leyendo historial: {e}"
        )

        raise HTTPException(
            status_code=500,
            detail="No se pudo consultar el historial antifraude"
        )
