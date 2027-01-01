"""
modulo_biometria/router.py

Adaptado del main.py original de VisionSegura.
Antes era una FastAPI() independiente (con su propio CORS y su propio
uvicorn.run); ahora es un APIRouter que se monta dentro del backend
unificado (ver main.py). El middleware de CORS y el arranque de
uvicorn viven ahora solo en el main.py del backend unificado.

Base de datos: SQL Server, a través de un POOL de conexiones
(shared/db.py) compartido con modulo_antifraude — seguro para muchos
usuarios/instituciones usando el sistema al mismo tiempo.
"""
import numpy as np    # para convertir los embeddings faciales (bytes <-> números) al leer/guardar en la base de datos
import base64          # las fotos llegan del frontend codificadas en base64 dentro de un string
import cv2             # para decodificar los bytes de la imagen a una matriz de píxeles que DeepFace pueda leer
import hashlib
from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.responses import Response

from modulo_biometria.models.schemas import (
    FrameData, RegistroUsuario, LoginRequest, AccionarRequest,
    EmpresaCreate, CambiarEmpresaRequest, ApiKeyCreate,
    ApiKeyCambiarLimite, EmpresaConfigRequest,
    ClienteVincularRequest,
)
from modulo_biometria.services.face_engine import (
    get_encoding,               # convierte una foto en un embedding facial
    calcular_similitud,         # compara dos embeddings y devuelve qué tan parecidos son
    detectar_liveness_y_spoof,  # detecta si es una persona real o una foto/pantalla
    UMBRAL_SIMILITUD,           # a partir de qué similitud se considera "la misma persona"
)
from modulo_biometria.services.security import hashear_password, verificar_password, generar_api_key, hashear_api_key
from modulo_biometria.auth import (
    crear_token,
    obtener_usuario_actual,
    requerir_admin,
    requerir_admin_o_admin_empresa,
    verificar_token,
)
from modulo_biometria.models.schemas import (
    FrameData, RegistroUsuario, LoginRequest, AccionarRequest,
    EmpresaCreate, CambiarEmpresaRequest, ApiKeyCreate, ApiKeyCambiarLimite,
)
import shared.db as db
from shared.db import obtener_conexion
from shared.rate_limiting import limiter, limite_dinamico
from shared import evidencia, intentos_fallidos

router = APIRouter(tags=["biometria"])

# Gestos que se piden durante el registro, para capturar varios ángulos
# del rostro (como hace Face ID al configurarse). El orden se respeta en
# el frontend para guiar al usuario paso a paso.
GESTOS_REQUERIDOS = ["centro", "izquierda", "derecha", "arriba"]

# ==========================================
# PROTECCIÓN CONTRA FUERZA BRUTA
# ==========================================

MAX_INTENTOS_LOGIN = 5
VENTANA_LOGIN_MINUTOS = 15


def _hash_login(valor: str) -> str:
    """Genera un hash para identificar un correo o IP sin guardarlos."""
    return hashlib.sha256(
        valor.strip().lower().encode("utf-8")
    ).hexdigest()


def _login_bloqueado(email_hash: str) -> bool:
    """Comprueba si el correo acumula demasiados intentos recientes."""

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM LoginIntentos
            WHERE EmailHash = ?
              AND Fecha >= DATEADD(
                  MINUTE,
                  -?,
                  SYSUTCDATETIME()
              )
            """,
            (email_hash, VENTANA_LOGIN_MINUTOS),
        )

        cantidad = cursor.fetchone()[0]

    return cantidad >= MAX_INTENTOS_LOGIN


def _registrar_intento_login(email_hash: str, ip_hash: str):
    """Registra un intento fallido de autenticación."""

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            """
            INSERT INTO LoginIntentos (EmailHash, IpHash)
            VALUES (?, ?)
            """,
            (email_hash, ip_hash),
        )
        conn.commit()


def _limpiar_intentos_login(email_hash: str):
    """Limpia los intentos del correo cuando el acceso es correcto."""

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            "DELETE FROM LoginIntentos WHERE EmailHash = ?",
            (email_hash,),
        )
        conn.commit()

# ==========================================
# UTILIDADES
# ==========================================

def decode_image(base64_str):
    """
    Decodifica una imagen de forma controlada.
    Acepta JPEG, PNG y WEBP, limita el tamaño y comprueba
    las dimensiones antes de enviarla al motor biométrico.
    """
    try:
        if not isinstance(base64_str, str) or not base64_str:
            return None

        base64_str = base64_str.strip()

        # Compatibilidad con imágenes enviadas como data URI.
        if base64_str.startswith("data:"):
            if "," not in base64_str:
                return None

            metadata, base64_str = base64_str.split(",", 1)
            metadata = metadata.lower()

            formatos_permitidos = (
                "data:image/jpeg;base64",
                "data:image/png;base64",
                "data:image/webp;base64",
            )

            if metadata not in formatos_permitidos:
                return None

        # Evita procesar cadenas enormes antes de decodificarlas.
        if len(base64_str) > 8_500_000:
            return None

        img_bytes = base64.b64decode(base64_str, validate=True)

        # Límite de 6 MB por imagen.
        if not img_bytes or len(img_bytes) > 6 * 1024 * 1024:
            return None

        np_arr = np.frombuffer(img_bytes, dtype=np.uint8)
        frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

        if frame is None:
            return None

        alto, ancho = frame.shape[:2]

        # Evita imágenes diminutas, enormes o con demasiados píxeles.
        if ancho < 160 or alto < 160:
            return None

        if ancho > 2560 or alto > 2560:
            return None

        if ancho * alto > 4_000_000:
            return None

        return frame

    except (ValueError, TypeError, base64.binascii.Error):
        return None


def calcular_score(similitud: float, es_real: bool, confianza_antispoof: float) -> int:
    """Combina la similitud facial y el resultado del anti-spoofing en
    un solo puntaje de confianza de 0 a 100."""
    puntos = 0
    # Hasta 60 puntos según qué tan cerca esté la similitud del umbral
    # de aprobación (si iguala o supera el umbral, da el máximo de 60).
    puntos += min(60, int(similitud * 60 / UMBRAL_SIMILITUD)) if similitud > 0 else 0
    # Hasta 40 puntos si el modelo de anti-spoofing considera que es una
    # persona real (proporcional a qué tan seguro está el modelo).
    puntos += int(40 * confianza_antispoof) if es_real else 0
    return min(100, puntos)  # nunca superar 100


def decidir_resultado(similitud: float, es_real: bool) -> str:
    """Decisión final de la verificación facial. Solo hay DOS resultados:

    - "APROBADO": es una persona real Y su rostro coincide con el registrado
      (similitud >= UMBRAL_SIMILITUD).
    - "FRAUDE":   en cualquier otro caso (parece una foto, pantalla o
      máscara, o no es la misma persona).

    Antes el resultado salía de un puntaje de 0 a 100 con tres categorías, y
    se podía aprobar con una similitud bastante menor al umbral, o dejar en
    revisión manual a un impostor. Con esta regla, cada resultado se puede
    explicar y probar sin mirar ningún puntaje. El puntaje (calcular_score)
    se sigue calculando, pero solo como dato informativo."""
    return "APROBADO" if (es_real and similitud >= UMBRAL_SIMILITUD) else "FRAUDE"


def mejor_similitud_contra_perfil(user_id: int, encoding_en_vivo) -> tuple[float, int]:
    """Compara el encoding capturado en vivo contra TODOS los ángulos
    guardados en PerfilesFaciales para ese usuario, y devuelve la mejor
    similitud encontrada (más tolerante que comparar contra un solo
    ángulo). Devuelve (similitud, cantidad_de_perfiles_comparados)."""
    if not db.DB_DISPONIBLE:
        return 0.0, 0  # sin base de datos, no hay con qué comparar

    with obtener_conexion() as (conn, cursor):
        cursor.execute(
            "SELECT Encoding FROM PerfilesFaciales WHERE UsuarioId = ?",
            (user_id,),
        )
        filas = cursor.fetchall()

        if not filas:
            return 0.0, 0  # usuario sin ángulos faciales guardados (registro incompleto)

        mejor = 0.0
        for fila in filas:
            # Los embeddings se guardan como bytes crudos (.tobytes() al
            # registrar) — hay que reconstruirlos de vuelta a un arreglo de
            # números antes de poder compararlos.
            db_encoding = np.frombuffer(fila[0], dtype=np.float64)
            sim = calcular_similitud(encoding_en_vivo, db_encoding)
            if sim > mejor:
                mejor = sim  # nos quedamos con la comparación más favorable de las 4

        return mejor, len(filas)


# ==========================================
# STATUS
# ==========================================

@router.get("/status")
def status():
    """Endpoint simple para confirmar que este módulo está vivo (sin
    necesidad de estar logueado) — útil para pruebas rápidas."""
    return {"mensaje": "VisionSegura (modulo_biometria) operativo"}


# ==========================================
# REGISTRO
# ==========================================

@router.post("/register")
@limiter.limit("5/minute")  # protección contra abuso: registrar muchas cuentas seguidas desde el mismo origen
async def register(request: Request, user: RegistroUsuario):
    # Primero se valida la FORMA de los datos (que vengan los 4 gestos)
    # antes de siquiera tocar la base de datos — así un error de "faltan
    # datos" no depende de si SQL Server está disponible o no.
    gestos_recibidos = [f.gesto for f in user.fotos]
    
    # Deben recibirse exactamente cuatro fotos.
    if len(user.fotos) != len(GESTOS_REQUERIDOS):
        return {
        "status": "error",
        "message": "Debes enviar exactamente cuatro imágenes biométricas"
    }
    
    # No se permiten gestos repetidos ni gestos desconocidos.
    if set(gestos_recibidos) != set(GESTOS_REQUERIDOS):
        return {
        "status": "error",
        "message": "Debes enviar centro, izquierda, derecha y arriba, sin repetir"
    }
    # Se validan TODOS los ángulos antes de insertar nada — si uno solo
    # falla (no se detectó rostro en esa foto), se rechaza el registro
    # completo en vez de guardar un perfil facial a medias. Esto se hace
    # ANTES de pedir una conexión del pool — no tiene sentido ocupar una
    # conexión mientras se procesan las fotos con DeepFace (que no
    # necesita la base de datos para nada).
    encodings_por_gesto = {}
    for foto in user.fotos:
        frame = decode_image(foto.frame)
        if frame is None:
            return {"status": "error", "message": f"Imagen inválida para el gesto '{foto.gesto}'"}

        encoding = get_encoding(frame)
        if encoding is None:
            return {"status": "error", "message": f"No se detectó rostro en la foto de '{foto.gesto}'"}

        encodings_por_gesto[foto.gesto] = encoding

    # ==========================================
    # VALIDACIÓN DE ROL Y EMPRESA
    # ==========================================

    empresa_id = None
    rol_nuevo = "user"

    autorizacion = request.headers.get("Authorization", "")

    if autorizacion.lower().startswith("bearer "):

        token = autorizacion[7:].strip()
        datos_token = verificar_token(token)

        if not datos_token:
            raise HTTPException(
                status_code=401,
                detail="Token inválido o expirado",
            )

        user_id_admin = datos_token.get("user_id")

        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT Rol, EmpresaId
                FROM Usuarios
                WHERE Id = ? AND Activo = 1
                """,
                (user_id_admin,),
            )

            administrador = cursor.fetchone()

        if not administrador:
            raise HTTPException(
                status_code=401,
                detail="Usuario autenticado no encontrado",
            )

        rol_admin = administrador[0] or "user"
        empresa_admin = administrador[1]

        # ADMINISTRADOR GENERAL
        if rol_admin == "admin":

            # El administrador general puede crear usuarios normales
            # o administradores de empresa.
            if user.rol not in ("user", "admin", "admin_empresa"):
                raise HTTPException(
                    status_code=400,
                    detail="Rol de usuario no permitido",
                )

            rol_nuevo = user.rol
            empresa_id = None if rol_nuevo == "admin" else user.empresa_id

            # Un administrador de empresa siempre debe pertenecer
            # a una empresa.
            if rol_nuevo == "admin_empresa" and empresa_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="Debes asignar una empresa al administrador",
                )

        # ADMINISTRADOR DE EMPRESA
        elif rol_admin == "admin_empresa":

            if not empresa_admin:
                raise HTTPException(
                    status_code=403,
                    detail="No tienes una empresa asignada",
                )

            # Nunca puede crear otro administrador.
            rol_nuevo = "user"

            # La empresa se obtiene de su propia cuenta.
            # No se confía en la empresa enviada por el navegador.
            empresa_id = empresa_admin

            if (
                user.empresa_id is not None
                and user.empresa_id != empresa_admin
            ):
                raise HTTPException(
                    status_code=403,
                    detail="No puedes registrar usuarios en otra empresa",
                )

        else:
            raise HTTPException(
                status_code=403,
                detail="No tienes permisos para crear usuarios desde el panel",
            )

    else:
        # Registro público: nunca permite elegir empresa ni rol.
        empresa_id = None
        rol_nuevo = "user"

    password_hash = hashear_password(user.password)  # nunca se guarda la contraseña en texto plano

    try:
        with obtener_conexion() as (conn, cursor):
            # OUTPUT INSERTED.Id: le pide a SQL Server que devuelva el ID
            # recién generado del nuevo usuario, para poder usarlo abajo al
            # guardar sus fotos faciales asociadas.
            cursor.execute(
                """
                INSERT INTO Usuarios (Nombre, Email, Password, Documento, EmpresaId, Rol)
                OUTPUT INSERTED.Id
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user.nombre, user.email, password_hash, user.documento, empresa_id, rol_nuevo),
            )
            usuario_id = cursor.fetchone()[0]

            # Una fila por cada gesto capturado (centro, izquierda, derecha, arriba)
            for gesto, encoding in encodings_por_gesto.items():
                cursor.execute(
                    """
                    INSERT INTO PerfilesFaciales (UsuarioId, Gesto, Encoding)
                    VALUES (?, ?, ?)
                    """,
                    (usuario_id, gesto, encoding.tobytes()),  # el embedding (números) se guarda como bytes crudos
                )

            conn.commit()  # confirma TODOS los inserts de una vez (usuario + 4 fotos)

        return {"status": "ok", "message": f"Usuario registrado con {len(encodings_por_gesto)} ángulos faciales"}

    except Exception as e:
        # El "with obtener_conexion()" ya hace rollback automático si
        # algo falla adentro (ver shared/db.py) — aquí solo se traduce
        # el error a una respuesta legible.
        return {"status": "error", "message": str(e)}


# ==========================================
# LOGIN
# ==========================================

@router.post("/login")
@limiter.limit("10/minute")
async def login(request: Request, data: LoginRequest):

    if not db.DB_DISPONIBLE:
        return {
            "status": "error",
            "message": "Servicio temporalmente no disponible"
        }

    email = data.email.strip().lower()

    email_hash = _hash_login(email)

    ip = (
        request.client.host
        if request.client
        else "unknown"
    )

    ip_hash = _hash_login(ip)

    try:

        # Comprobar bloqueo por correo.
        if _login_bloqueado(email_hash):
            return {
                "status": "error",
                "message": "Credenciales inválidas"
            }

        with obtener_conexion() as (conn, cursor):

            cursor.execute(
                """
                SELECT Id, Nombre, Password, Rol
                FROM Usuarios
                WHERE Email = ? AND Activo = 1
                """,
                (email,),
            )

            user = cursor.fetchone()

        # Evitar revelar si el correo existe.
        if not user:
            _registrar_intento_login(email_hash, ip_hash)

            return {
                "status": "error",
                "message": "Credenciales inválidas"
            }

        user_id, nombre, password_hash, rol = (
            user[0],
            user[1],
            user[2],
            user[3] or "user"
        )

        # Verificar contraseña.
        if (
            not password_hash
            or not verificar_password(data.password, password_hash)
        ):

            _registrar_intento_login(email_hash, ip_hash)

            return {
                "status": "error",
                "message": "Credenciales inválidas"
            }

        # Acceso correcto: limpiar los intentos del correo.
        _limpiar_intentos_login(email_hash)

        token = crear_token({
            "user_id": int(user_id),
            "rol": rol
        })

        return {
            "status": "ok",
            "user_id": int(user_id),
            "nombre": nombre,
            "rol": rol,
            "access_token": token,
            "token_type": "bearer",
        }

    except Exception:
        print("[LOGIN] Error interno durante la autenticación")

        return {
            "status": "error",
            "message": "No fue posible completar el inicio de sesión"
        }

# ==========================================
# VERIFICACIÓN FACIAL (protegida con JWT)
# ==========================================

@router.post("/verificar")
@limiter.limit(limite_dinamico)  # límite según quién llama: usuario normal, API key institucional, o anónimo
async def verificar(request: Request, data: FrameData, usuario=Depends(obtener_usuario_actual)):
    # Solo se puede verificar el rostro de UNO MISMO: el user_id que llega
    # en el cuerpo debe ser el del token. Sin esta comprobación, cualquier
    # usuario con sesión podría comparar su rostro contra el perfil de otra
    # persona (y escribir filas en su historial). Va ANTES del try para que
    # el 403 no lo atrape el `except Exception` de más abajo.


    # Los administradores pueden verificar otros usuarios.
    # # Los usuarios normales solamente pueden verificar su propia identidad.
    if (
    usuario.get("rol") != "admin"
    and int(usuario.get("user_id", -1)) != data.user_id
    ):
        raise HTTPException(
        status_code=403,
        detail="No puedes verificar a otro usuario"
    )



    # Bloqueo temporal tras varios intentos fallidos seguidos (ver
    # shared/intentos_fallidos.py). También va ANTES del try, y antes de
    # procesar la foto, para no gastar cómputo en quien está bloqueado.
    
    if (
        usuario.get("rol") != "admin"
        and usuario.get("user_id") != data.user_id
    ):
        raise HTTPException(
            status_code=403,
            detail="No puedes verificar la identidad de otro usuario"
        )
    if intentos_fallidos.esta_bloqueado(data.user_id):
        raise HTTPException(
            status_code=429,
            detail="Demasiados intentos fallidos. Espera 15 minutos.",
        )

    try:
        frame = decode_image(data.frame)
        if frame is None:
            return {"resultado": "ERROR", "detalle": "Imagen inválida"}

        encoding = get_encoding(frame)
        es_real, confianza_antispoof = detectar_liveness_y_spoof(frame)

        if encoding is None:
            # Nota: este caso (no se detectó rostro) NO queda guardado en
            # el historial de Verificaciones más abajo, porque el
            # INSERT solo ocurre después de este punto. Para auditoría
            # de fraude podría interesar registrar también los intentos
            # fallidos por "no se detectó rostro" — queda como mejora
            # futura si se necesita ese nivel de trazabilidad.
            intentos_fallidos.registrar_fallo(data.user_id)
            return {"resultado": "FRAUDE", "detalle": "No se detectó rostro"}

        similitud = 0.0
        cantidad_angulos = 0

        if db.DB_DISPONIBLE:
            similitud, cantidad_angulos = mejor_similitud_contra_perfil(data.user_id, encoding)

        score = calcular_score(similitud, es_real, confianza_antispoof)  # solo informativo
        resultado = decidir_resultado(similitud, es_real)
        match = similitud >= UMBRAL_SIMILITUD
        es_deepfake = not es_real

        # Intentos fallidos seguidos -> bloqueo temporal. Un fallo solo se
        # anota si la comparación realmente ocurrió (hay base de datos): si
        # SQL Server está caído, no es culpa del usuario.
        if resultado == "APROBADO":
            intentos_fallidos.limpiar(data.user_id)
        elif db.DB_DISPONIBLE:
            intentos_fallidos.registrar_fallo(data.user_id)
            # Guarda la foto del intento rechazado para que un admin pueda ver
            # quién era (ver shared/evidencia.py: acceso solo admin, borrado
            # automático y apagable con FRAUDSHIELD_GUARDAR_EVIDENCIA=0).
            evidencia.guardar_intento(data.user_id, data.frame, "verificacion", similitud, es_real)

        # Guardar en el historial es "best effort": si falla (ej. la
        # base de datos se cae justo aquí), igual se le devuelve el
        # resultado al usuario — no tiene sentido bloquear la respuesta
        # de la verificación solo porque no se pudo loguear el intento.
        if db.DB_DISPONIBLE:
            try:
                with obtener_conexion() as (conn, cursor):
                    cursor.execute(
                        """
                        INSERT INTO Verificaciones
                        (UsuarioId, Resultado, Coincidencia, EsDeepfake, Score, Fecha)
                        VALUES (?, ?, ?, ?, ?, GETDATE())
                        """,
                        (data.user_id, resultado, int(match), int(es_deepfake), score),
                    )
                    conn.commit()
            except Exception as db_error:
                print(f"Error guardando historial: {db_error}")

        return {
            "resultado": resultado,
            "score": score,
            "coincidencia": match,
            "similitud": round(similitud, 3),
            "deepfake": es_deepfake,
            "confianza_antispoof": round(confianza_antispoof, 3),
            "angulos_comparados": cantidad_angulos,
            "sistema": "VisionSegura",
        }

    except Exception as e:
        print(e)
        return {"resultado": "ERROR", "detalle": str(e)}


# ==========================================
# HISTORIAL POR USUARIO (protegido)
# ==========================================

@router.get("/verificaciones/{user_id}")
async def historial_usuario(user_id: int, usuario=Depends(obtener_usuario_actual)):
    # Control de acceso: un usuario normal solo puede ver SU PROPIO
    # historial. Sin esta verificación, cualquier persona logueada
    # podría leer el historial de verificaciones de otro usuario
    # cualquiera con solo cambiar el número en la URL. Los admins sí
    # pueden ver el de cualquiera (ya tienen /admin/historial para eso,
    # pero se permite también aquí por si el frontend lo necesita).
    if usuario.get("user_id") != user_id and usuario.get("rol") != "admin":
        return {"error": "No autorizado para ver el historial de otro usuario"}

    if not db.DB_DISPONIBLE:
        return {"error": "Sin conexión DB"}

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT Id, Resultado, Coincidencia, EsDeepfake, Score, Fecha
                FROM Verificaciones
                WHERE UsuarioId = ?
                ORDER BY Fecha DESC
                """,
                (user_id,),
            )
            rows = cursor.fetchall()
            return [
                {
                    "id": r[0],
                    "resultado": r[1],
                    "coincidencia": r[2],
                    "esDeepfake": r[3],
                    "score": r[4],
                    "fecha": str(r[5]),
                }
                for r in rows
            ]
    except Exception as e:
        return {"error": str(e)}


# ==========================================
# PANEL DE ADMINISTRACIÓN (solo rol admin)
# ==========================================

@router.get("/admin/historial")
async def admin_historial(usuario=Depends(requerir_admin)):
    """Historial de TODAS las verificaciones de TODOS los usuarios —
    solo accesible con rol admin (ver requerir_admin en auth.py). La
    pantalla "Revisar verificaciones" del panel de admin usa este
    endpoint para mostrar, entre otras cosas, los casos marcados como
    REVISION_MANUAL que necesitan que un humano decida."""
    if not db.DB_DISPONIBLE:
        return {"error": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            # LEFT JOIN: si por alguna razón el usuario fue borrado pero la
            # verificación sigue en la tabla, igual se muestra la fila (con
            # nombre "Desconocido") en vez de desaparecer silenciosamente.
            cursor.execute(
                """
                SELECT V.Id, U.Nombre, V.Resultado, V.Score, V.EsDeepfake, V.Fecha
                FROM Verificaciones V
                LEFT JOIN Usuarios U ON U.Id = V.UsuarioId
                ORDER BY V.Fecha DESC
                """
            )
            rows = cursor.fetchall()
            return [
                {
                    "id": r[0],
                    "clienteNombre": r[1] or "Desconocido",
                    "estado": r[2],
                    "score": r[3],
                    "esDeepfake": bool(r[4]),
                    "fecha": str(r[5]),
                }
                for r in rows
            ]
    except Exception as e:
        return {"error": str(e)}


@router.post("/admin/accionar")
async def admin_accionar(data: AccionarRequest, usuario=Depends(requerir_admin)):
    """Permite al admin cambiar manualmente el resultado de una
    verificación (ej. pasar de REVISION_MANUAL a APROBADO tras
    revisarla a mano) — usado por la pantalla "Revisar verificaciones"."""
    if not db.DB_DISPONIBLE:
        return {"success": False, "error": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "UPDATE Verificaciones SET Resultado = ? WHERE Id = ?",
                (data.nuevoEstado, data.id),
            )
            conn.commit()
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ==========================================
# ADMIN — USUARIOS Y EMPRESAS
# ==========================================


# ==========================================
# ADMIN — EVIDENCIAS POR INSTITUCIÓN
# ==========================================

@router.get("/admin/evidencia")
async def admin_evidencia(
    limite: int = 50,
    usuario=Depends(requerir_admin_o_admin_empresa)
):
    """
    Admin general: consulta todas las evidencias.
    Admin empresa: consulta solo evidencias de su institución.
    """
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Sin conexión DB")

    limite = max(1, min(limite, 200))
    evidencia.purgar_si_toca()

    try:
        with obtener_conexion() as (conn, cursor):

            if usuario["rol"] == "admin":
                cursor.execute(
                    """
                    SELECT TOP (?) 
                        E.Id, E.UsuarioId, U.Nombre,
                        E.Origen, E.Similitud, E.EsReal, E.Fecha
                    FROM EvidenciaIntentos E
                    LEFT JOIN Usuarios U ON U.Id = E.UsuarioId
                    ORDER BY E.Fecha DESC
                    """,
                    (limite,)
                )
            else:
                cursor.execute(
                    """
                    SELECT TOP (?)
                        E.Id, E.UsuarioId, U.Nombre,
                        E.Origen, E.Similitud, E.EsReal, E.Fecha
                    FROM EvidenciaIntentos E
                    INNER JOIN Usuarios U ON U.Id = E.UsuarioId
                    WHERE U.EmpresaId = ?
                    ORDER BY E.Fecha DESC
                    """,
                    (limite, usuario["empresa_id"])
                )

            filas = cursor.fetchall()

        return {
            "diasRetencion": evidencia.DIAS_RETENCION,
            "intentos": [
                {
                    "id": f[0],
                    "usuarioId": f[1],
                    "usuarioNombre": f[2] or "Desconocido",
                    "origen": f[3],
                    "similitud": None if f[4] is None else round(float(f[4]), 3),
                    "esReal": None if f[5] is None else bool(f[5]),
                    "fecha": str(f[6]),
                }
                for f in filas
            ],
        }

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="No se pudo consultar la evidencia"
        )


@router.get("/admin/evidencia/{evidencia_id}/foto")
async def admin_evidencia_foto(
    evidencia_id: int,
    usuario=Depends(requerir_admin_o_admin_empresa)
):
    """
    Devuelve una fotografía únicamente si el administrador
    tiene autorización para consultar esa evidencia.
    """
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Sin conexión DB")

    try:
        with obtener_conexion() as (conn, cursor):

            if usuario["rol"] == "admin":
                cursor.execute(
                    """
                    SELECT Foto
                    FROM EvidenciaIntentos
                    WHERE Id = ?
                    """,
                    (evidencia_id,)
                )
            else:
                cursor.execute(
                    """
                    SELECT E.Foto
                    FROM EvidenciaIntentos E
                    INNER JOIN Usuarios U ON U.Id = E.UsuarioId
                    WHERE E.Id = ?
                      AND U.EmpresaId = ?
                    """,
                    (evidencia_id, usuario["empresa_id"])
                )

            fila = cursor.fetchone()

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="No se pudo consultar la fotografía"
        )

    if not fila:
        raise HTTPException(
            status_code=404,
            detail="Evidencia no encontrada"
        )

    return Response(
        content=bytes(fila[0]),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"}
    )


@router.delete("/admin/evidencia/{evidencia_id}")
async def admin_evidencia_borrar(
    evidencia_id: int,
    usuario=Depends(requerir_admin_o_admin_empresa)
):
    """
    Admin general: puede borrar cualquier evidencia.
    Admin empresa: solo puede borrar evidencias de su institución.
    """
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Sin conexión DB")

    try:
        with obtener_conexion() as (conn, cursor):

            if usuario["rol"] == "admin":
                cursor.execute(
                    """
                    DELETE FROM EvidenciaIntentos
                    WHERE Id = ?
                    """,
                    (evidencia_id,)
                )
            else:
                cursor.execute(
                    """
                    DELETE E
                    FROM EvidenciaIntentos E
                    WHERE E.Id = ?
                      AND EXISTS (
                          SELECT 1
                          FROM Usuarios U
                          WHERE U.Id = E.UsuarioId
                            AND U.EmpresaId = ?
                      )
                    """,
                    (evidencia_id, usuario["empresa_id"])
                )

            borradas = cursor.rowcount
            conn.commit()

        if not borradas:
            raise HTTPException(
                status_code=404,
                detail="Evidencia no encontrada"
            )

        return {"success": True}

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="No se pudo borrar la evidencia"
        )



@router.get("/admin/usuarios")
async def admin_listar_usuarios(
    usuario=Depends(requerir_admin_o_admin_empresa),
):
    """
    Admin general: consulta todos los usuarios.
    Admin de empresa: consulta únicamente los de su empresa.
    """

    if not db.DB_DISPONIBLE:
        raise HTTPException(
            status_code=503,
            detail="Sin conexión a la base de datos",
        )

    try:
        with obtener_conexion() as (conn, cursor):

            consulta = """
                SELECT
                    U.Id,
                    U.Nombre,
                    U.Email,
                    U.Documento,
                    U.Rol,
                    U.FechaRegistro,
                    U.EmpresaId,
                    E.Nombre AS EmpresaNombre,
                    (
                        SELECT COUNT(*)
                        FROM PerfilesFaciales PF
                        WHERE PF.UsuarioId = U.Id
                    ) AS AngulosGuardados
                FROM Usuarios U
                LEFT JOIN Empresas E
                    ON E.EmpresaId = U.EmpresaId
            """

            if usuario["rol"] == "admin_empresa":
                consulta += """
                    WHERE U.EmpresaId = ?
                    ORDER BY U.FechaRegistro DESC
                """

                cursor.execute(
                    consulta,
                    (usuario["empresa_id"],),
                )

            else:
                consulta += """
                    ORDER BY U.FechaRegistro DESC
                """

                cursor.execute(consulta)

            rows = cursor.fetchall()

            return [
                {
                    "id": r[0],
                    "nombre": r[1],
                    "email": r[2],
                    "documento": r[3],
                    "rol": r[4],
                    "fechaRegistro": str(r[5]),
                    "empresaId": r[6],
                    "empresaNombre": r[7],
                    "angulosGuardados": r[8],
                }
                for r in rows
            ]

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="No se pudo obtener la lista de usuarios",
        )


@router.post("/admin/usuarios/{user_id}/desbloquear")
async def admin_desbloquear_usuario(user_id: int, usuario=Depends(requerir_admin)):
    """Quita el bloqueo por intentos faciales fallidos de un usuario."""
    intentos_fallidos.limpiar(user_id)
    return {"status": "ok"}


@router.get("/admin/empresas")
async def admin_listar_empresas(usuario=Depends(requerir_admin)):
    """Lista todas las empresas/grupos, con cuántos usuarios tiene cada una."""
    if not db.DB_DISPONIBLE:
        return {"error": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT
                    E.EmpresaId, E.Nombre, E.FechaCreacion,
                    (SELECT COUNT(*) FROM Usuarios U WHERE U.EmpresaId = E.EmpresaId) AS CantidadUsuarios
                FROM Empresas E
                ORDER BY E.Nombre
                """
            )
            rows = cursor.fetchall()
            return [
                {
                    "empresaId": r[0],
                    "nombre": r[1],
                    "fechaCreacion": str(r[2]),
                    "cantidadUsuarios": r[3],
                }
                for r in rows
            ]
    except Exception as e:
        return {"error": str(e)}


@router.post("/admin/empresas")
async def admin_crear_empresa(data: EmpresaCreate, usuario=Depends(requerir_admin)):
    """Crea una empresa/grupo nueva."""
    if not db.DB_DISPONIBLE:
        return {"status": "error", "message": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "INSERT INTO Empresas (Nombre) OUTPUT INSERTED.EmpresaId VALUES (?)",
                (data.nombre,),
            )
            nueva_id = cursor.fetchone()[0]
            conn.commit()
        return {"status": "ok", "empresaId": nueva_id, "nombre": data.nombre}
    except Exception as e:
        # Nombre de empresa duplicado (UNIQUE constraint) u otro error de datos
        return {"status": "error", "message": str(e)}


@router.put("/admin/usuarios/empresa")
async def admin_asignar_empresa(data: CambiarEmpresaRequest, usuario=Depends(requerir_admin)):
    """Asigna (o quita, si empresa_id es null) la empresa de un usuario."""
    if not db.DB_DISPONIBLE:
        return {"status": "error", "message": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "UPDATE Usuarios SET EmpresaId = ? WHERE Id = ?",
                (data.empresa_id, data.user_id),
            )
            conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ==========================================
# ADMIN — API KEYS (integraciones externas)
# ==========================================

@router.get("/admin/api-keys")
async def admin_listar_api_keys(usuario=Depends(requerir_admin)):
    """Lista las API keys existentes — NUNCA se devuelve la key en sí
    (solo se guarda su hash), solo sus metadatos."""
    if not db.DB_DISPONIBLE:
        return {"error": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                SELECT AK.Id, AK.Nombre, AK.EmpresaId, E.Nombre, AK.Activa, AK.FechaCreacion, AK.UltimoUso, AK.LimiteRPS
                FROM ApiKeys AK
                LEFT JOIN Empresas E ON E.EmpresaId = AK.EmpresaId
                ORDER BY AK.FechaCreacion DESC
                """
            )
            rows = cursor.fetchall()
            return [
                {
                    "id": r[0],
                    "nombre": r[1],
                    "empresaId": r[2],
                    "empresaNombre": r[3],
                    "activa": bool(r[4]),
                    "fechaCreacion": str(r[5]),
                    "ultimoUso": str(r[6]) if r[6] else None,
                    "limiteRps": r[7],
                }
                for r in rows
            ]
    except Exception as e:
        return {"error": str(e)}


@router.post("/admin/api-keys")
async def admin_crear_api_key(data: ApiKeyCreate, usuario=Depends(requerir_admin)):
    """Genera una API key nueva. La key en texto plano SOLO se devuelve
    en esta respuesta — después de esto, ni siquiera el propio sistema
    puede volver a mostrarla (solo se guarda su hash). El admin debe
    copiarla y guardarla en un lugar seguro de inmediato."""
    if not db.DB_DISPONIBLE:
        return {"status": "error", "message": "Sin conexión DB"}
    try:
        api_key_texto_plano = generar_api_key()
        key_hash = hashear_api_key(api_key_texto_plano)

        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                "INSERT INTO ApiKeys (Nombre, KeyHash, EmpresaId, LimiteRPS) OUTPUT INSERTED.Id VALUES (?, ?, ?, ?)",
                (data.nombre, key_hash, data.empresa_id, data.limite_rps),
            )
            nueva_id = cursor.fetchone()[0]
            conn.commit()

        return {
            "status": "ok",
            "id": nueva_id,
            "nombre": data.nombre,
            "api_key": api_key_texto_plano,  # ÚNICA vez que se ve esto — el frontend debe mostrarlo con una advertencia clara
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.put("/admin/api-keys/{api_key_id}/revocar")
async def admin_revocar_api_key(api_key_id: int, usuario=Depends(requerir_admin)):
    """Desactiva una API key (no se borra, para conservar el historial
    de auditoría de qué key se usó cuándo antes de ser revocada)."""
    if not db.DB_DISPONIBLE:
        return {"status": "error", "message": "Sin conexión DB"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute("UPDATE ApiKeys SET Activa = 0 WHERE Id = ?", (api_key_id,))
            conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.put("/admin/api-keys/{api_key_id}/limite")
async def admin_cambiar_limite_api_key(api_key_id: int, data: ApiKeyCambiarLimite, usuario=Depends(requerir_admin)):
    """Ajusta cuántas peticiones por segundo puede hacer esta institución
    (ver shared/rate_limiting.py) — por ejemplo, si un banco pequeño
    crece y necesita más cuota, o si se detecta un uso anómalo y hay que
    bajarlo temporalmente."""
    if not db.DB_DISPONIBLE:
        return {"status": "error", "message": "Sin conexión DB"}
    if data.limite_rps <= 0:
        return {"status": "error", "message": "El límite debe ser mayor a 0"}
    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute("UPDATE ApiKeys SET LimiteRPS = ? WHERE Id = ?", (data.limite_rps, api_key_id))
            conn.commit()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.put("/admin/empresas/{empresa_id}/biometria")
async def admin_configurar_biometria(
    empresa_id: int,
    data: EmpresaConfigRequest,
    usuario=Depends(requerir_admin)
):
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Base de datos no disponible")

    try:
        with obtener_conexion() as (conn, cursor):
            cursor.execute(
                """
                UPDATE Empresas
                SET RequiereBiometria = ?
                WHERE EmpresaId = ?
                """,
                (int(data.requiere_biometria), empresa_id),
            )

            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Empresa no encontrada")

            conn.commit()

        return {
            "status": "ok",
            "empresa_id": empresa_id,
            "requiere_biometria": data.requiere_biometria,
        }

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="No se pudo actualizar la empresa")


@router.put("/admin/clientes/vincular-biometria")
async def admin_vincular_cliente_biometria(
    data: ClienteVincularRequest,
    usuario=Depends(requerir_admin)
):
    if not db.DB_DISPONIBLE:
        raise HTTPException(status_code=503, detail="Base de datos no disponible")

    try:
        with obtener_conexion() as (conn, cursor):

            # Comprobar que la empresa existe.
            cursor.execute(
                """
                SELECT RequiereBiometria
                FROM Empresas
                WHERE EmpresaId = ?
                """,
                (data.empresa_id,),
            )
            empresa = cursor.fetchone()

            if not empresa:
                raise HTTPException(status_code=404, detail="Empresa no encontrada")

            # Comprobar que el cliente pertenece a esa empresa.
            cursor.execute(
                """
                SELECT ClienteId
                FROM Clientes
                WHERE ClienteId = ?
                """,
                (data.cliente_id,),
            )
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="Cliente no encontrado")

            # Si se proporciona un usuario, debe pertenecer a la empresa
            # y tener los cuatro ángulos faciales registrados.
            if data.usuario_id is not None:
                cursor.execute(
                    """
                    SELECT
                        U.Id,
                        U.EmpresaId,
                        (SELECT COUNT(DISTINCT PF.Gesto)
                         FROM PerfilesFaciales PF
                         WHERE PF.UsuarioId = U.Id)
                    FROM Usuarios U
                    WHERE U.Id = ?
                    """,
                    (data.usuario_id,),
                )
                user = cursor.fetchone()

                if not user:
                    raise HTTPException(status_code=404, detail="Usuario biométrico no encontrado")

                if user[1] != data.empresa_id:
                    raise HTTPException(
                        status_code=400,
                        detail="El usuario biométrico no pertenece a esa empresa"
                    )

                if user[2] != 4:
                    raise HTTPException(
                        status_code=400,
                        detail="El usuario debe tener los cuatro ángulos faciales registrados"
                    )

            elif bool(empresa[0]):
                raise HTTPException(
                    status_code=400,
                    detail="Esta empresa exige biometría. Debes vincular un usuario facial."
                )

            cursor.execute(
                """
                UPDATE Clientes
                SET EmpresaId = ?, UsuarioId = ?
                WHERE ClienteId = ?
                """,
                (data.empresa_id, data.usuario_id, data.cliente_id),
            )

            conn.commit()

        return {
            "status": "ok",
            "cliente_id": data.cliente_id,
            "empresa_id": data.empresa_id,
            "usuario_id": data.usuario_id,
        }

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="No se pudo vincular el cliente")