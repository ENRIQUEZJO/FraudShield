import os  # para leer la clave secreta desde una variable de entorno
from jose import JWTError, jwt  # librería para crear y verificar tokens JWT
from datetime import datetime, timedelta
from fastapi import Depends, HTTPException, status
from fastapi import HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials, APIKeyHeader  # extrae el token/API key de los headers de la petición

import shared.db as db
from shared.db import obtener_conexion
from modulo_biometria.services.security import verificar_api_key

# Clave secreta usada para "firmar" los tokens — con esto se puede
# verificar que un token no fue falsificado. Se lee de la variable de
# entorno VISIONSEGURA_SECRET_KEY; si no existe, usa un valor por
# defecto SOLO para desarrollo.
#
# En producción, define SECRET_KEY como variable de entorno.
# Nunca dejes una clave fija en el código fuente subido a un repositorio.
SECRET_KEY = os.getenv("VISIONSEGURA_SECRET_KEY")

if not SECRET_KEY or len(SECRET_KEY) < 32:
    raise RuntimeError(
        "ERROR DE SEGURIDAD: configura VISIONSEGURA_SECRET_KEY "
        "con una clave aleatoria de al menos 32 caracteres."
    )
ALGORITHM = "HS256"  # algoritmo de firma usado para los tokens JWT

# Objeto de FastAPI que sabe extraer el token del header Authorization
security_scheme = HTTPBearer()

# Objeto de FastAPI que sabe extraer una API key del header "X-API-Key".
# auto_error=False: si el header no viene, NO lanza error automáticamente
# — se necesita para poder ofrecer "JWT o API key, cualquiera de los
# dos sirve" en vez de exigir siempre las dos cosas.
api_key_scheme = APIKeyHeader(name="X-API-Key", auto_error=False)


def crear_token(data: dict):
    """Genera un JWT firmado a partir de un diccionario (ej. {"user_id": 5, "rol": "admin"}).
    El token expira a la hora de haberse creado."""
    to_encode = data.copy()  # copia para no modificar el diccionario original
    expire = datetime.utcnow() + timedelta(minutes=60)  # el token vale por 60 minutos desde ahora
    to_encode.update({"exp": expire})  # "exp" es el campo estándar de JWT para la fecha de expiración
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def verificar_token(token: str):
    """Decodifica y valida un JWT. Devuelve el contenido (payload) si es
    válido, o None si está expirado/corrupto/firmado con otra clave."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except JWTError:
        return None  # token inválido, expirado, o mal formado — no se lanza error aquí, se maneja arriba


def obtener_usuario_actual(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
):
    """
    Valida el JWT y consulta el rol y la empresa actuales
    directamente en SQL Server.

    Esto evita confiar en permisos antiguos guardados en un token.
    """
    payload = verificar_token(credentials.credentials)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
        )

    user_id = payload.get("user_id")

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token sin identificador de usuario",
        )

    if not db.DB_DISPONIBLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Base de datos no disponible",
        )

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT Id, Rol, EmpresaId
                FROM Usuarios
                WHERE Id = ? AND Activo = 1
                """,
                (user_id,),
            )

            fila = cursor.fetchone()

        if not fila:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="El usuario ya no existe",
            )

        return {
            **payload,
            "user_id": int(fila[0]),
            "rol": fila[1] or "user",
            "empresa_id": fila[2],
        }

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No se pudo validar el usuario",
        )

def requerir_admin(usuario=Depends(obtener_usuario_actual)):
    """Solo permite acceso al administrador general."""

    if usuario.get("rol") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requiere permisos de administrador general",
        )

    return usuario



def requerir_admin_o_admin_empresa(usuario=Depends(obtener_usuario_actual)):
    """
    Permite entrar al administrador general y al administrador de empresa.
    El rol y la empresa se consultan en SQL Server para no depender
    únicamente de los datos guardados en el token.
    """
    if not db.DB_DISPONIBLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Base de datos no disponible"
        )

    user_id = usuario.get("user_id")

    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token sin identificador de usuario"
        )

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "SELECT Rol, EmpresaId FROM Usuarios WHERE Id = ?",
                (user_id,)
            )
            fila = cursor.fetchone()

        if not fila:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Usuario no encontrado"
            )

        rol_db, empresa_id = fila

        if rol_db == "admin":
            return {
                **usuario,
                "rol": "admin",
                "empresa_id": empresa_id
            }

        if rol_db == "admin_empresa":
            if empresa_id is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="El administrador no tiene una institución asignada"
                )

            return {
                **usuario,
                "rol": "admin_empresa",
                "empresa_id": empresa_id
            }

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para consultar evidencias"
        )

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudieron validar los permisos"
        )


def _validar_api_key_contra_db(api_key: str):
    if not api_key or len(api_key) > 256:
        return None

    if not db.DB_DISPONIBLE:
        return None

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT Id, Nombre, EmpresaId, KeyHash
                FROM ApiKeys
                WHERE Activa = 1
                """
            )

            filas = cursor.fetchall()

            for fila in filas:
                key_id, nombre, empresa_id, key_hash = fila

                if verificar_api_key(api_key, key_hash):
                    cursor.execute(
                        """
                        UPDATE ApiKeys
                        SET UltimoUso = GETDATE()
                        WHERE Id = ?
                        """,
                        (key_id,)
                    )

                    conn.commit()

                    return {
                        "api_key_id": key_id,
                        "nombre": nombre,
                        "empresa_id": empresa_id
                    }

    except Exception:
        # No revelar detalles internos de la base de datos.
        return None

    return None


def obtener_usuario_o_api_key(
    credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer(auto_error=False)),
    api_key: str = Depends(api_key_scheme),
):
    """Dependencia flexible: acepta CUALQUIERA de los dos métodos de
    autenticación — un JWT normal (usuario logueado en la app) O una
    API key (sistema externo de un banco/institución integrado).
    Pensada para endpoints que ambos tipos de "cliente" necesitan usar,
    como la evaluación de riesgo de transacciones.

    Devuelve un diccionario con al menos "tipo": "usuario" o "api_key",
    para que el código de la ruta sepa distinguir de dónde vino la
    petición si lo necesita.
    """
    if credentials is not None:
        payload = verificar_token(credentials.credentials)
        if payload is not None:
            return {"tipo": "usuario", **obtener_usuario_actual(credentials)}

    if api_key:
        datos = _validar_api_key_contra_db(api_key)
        if datos is not None:
            return {"tipo": "api_key", **datos}

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Se requiere un token de sesión válido o una API key válida (header X-API-Key)",
    )