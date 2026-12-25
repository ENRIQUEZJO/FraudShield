"""
modulo_biometria/admin_usuarios.py

Gestión de usuarios y reactivación de API keys. Solo administrador general.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from modulo_biometria.auth import requerir_admin
from modulo_biometria.services.security import hashear_password
from shared.db import obtener_conexion, DB_DISPONIBLE
from shared import intentos_fallidos

router = APIRouter(tags=["admin-usuarios"])

ROLES = ("user", "admin", "admin_empresa")


class EditarUsuario(BaseModel):
    nombre: str
    email: str
    rol: str
    password: Optional[str] = None  # vacío = no cambiarla


class EstadoUsuario(BaseModel):
    activo: bool


class EliminarUsuario(BaseModel):
    email: str  # hay que escribirlo para confirmar


def _exigir_db():
    if not DB_DISPONIBLE:
        raise HTTPException(503, "Base de datos no disponible")


def _buscar(cursor, user_id: int):
    cursor.execute("SELECT Email, Rol, EmpresaId FROM Usuarios WHERE Id = ?", (user_id,))
    fila = cursor.fetchone()
    if not fila:
        raise HTTPException(404, "Usuario no encontrado")
    return fila


@router.get("/admin/usuarios-estado")
def estados(admin=Depends(requerir_admin)):
    """Quién está activo y quién tiene la verificación facial bloqueada."""
    _exigir_db()
    with obtener_conexion() as (conn, cursor):
        cursor.execute("SELECT Id, Activo FROM Usuarios")
        filas = cursor.fetchall()
    return {
        str(f[0]): {"activo": bool(f[1]), "bloqueado": intentos_fallidos.esta_bloqueado(f[0])}
        for f in filas
    }


@router.put("/admin/usuarios/{user_id}")
def editar(user_id: int, data: EditarUsuario, admin=Depends(requerir_admin)):
    _exigir_db()
    nombre = data.nombre.strip()
    email = data.email.strip().lower()

    if not nombre or len(nombre) > 100:
        raise HTTPException(400, "El nombre es obligatorio (máximo 100 caracteres)")
    if "@" not in email or len(email) > 100:
        raise HTTPException(400, "Correo no válido")
    if data.rol not in ROLES:
        raise HTTPException(400, "Rol no válido")
    if user_id == admin["user_id"] and data.rol != "admin":
        raise HTTPException(400, "No puedes quitarte tu propio rol de administrador")
    if data.password and not (8 <= len(data.password.encode("utf-8")) <= 72):
        raise HTTPException(400, "La contraseña debe tener entre 8 y 72 caracteres")

    with obtener_conexion() as (conn, cursor):
        _, _, empresa_id = _buscar(cursor, user_id)
        if data.rol == "admin_empresa" and empresa_id is None:
            raise HTTPException(400, "Primero asígnale una empresa")

        cursor.execute("SELECT Id FROM Usuarios WHERE Email = ? AND Id <> ?", (email, user_id))
        if cursor.fetchone():
            raise HTTPException(400, "Ese correo ya está en uso")

        cursor.execute(
            "UPDATE Usuarios SET Nombre = ?, Email = ?, Rol = ? WHERE Id = ?",
            (nombre, email, data.rol, user_id),
        )
        if data.password:
            cursor.execute(
                "UPDATE Usuarios SET Password = ? WHERE Id = ?",
                (hashear_password(data.password), user_id),
            )
        conn.commit()
    return {"status": "ok"}


@router.put("/admin/usuarios/{user_id}/estado")
def cambiar_estado(user_id: int, data: EstadoUsuario, admin=Depends(requerir_admin)):
    """Desactivar (temporal) o volver a activar."""
    _exigir_db()
    if user_id == admin["user_id"]:
        raise HTTPException(400, "No puedes desactivar tu propia cuenta")
    with obtener_conexion() as (conn, cursor):
        _buscar(cursor, user_id)
        cursor.execute("UPDATE Usuarios SET Activo = ? WHERE Id = ?", (int(data.activo), user_id))
        conn.commit()
    return {"status": "ok"}


@router.delete("/admin/usuarios/{user_id}")
def eliminar(user_id: int, data: EliminarUsuario, admin=Depends(requerir_admin)):
    """Borrado permanente. Conserva el historial de verificaciones y transferencias."""
    _exigir_db()
    if user_id == admin["user_id"]:
        raise HTTPException(400, "No puedes eliminar tu propia cuenta")

    # Todo en una transacción: si un paso falla, no se borra nada.
    with obtener_conexion() as (conn, cursor):
        email = _buscar(cursor, user_id)[0]
        if data.email.strip().lower() != (email or "").strip().lower():
            raise HTTPException(400, "El correo no coincide")

        for consulta in (
            "DELETE FROM EvidenciaIntentos WHERE UsuarioId = ?",
            "DELETE FROM PerfilesFaciales WHERE UsuarioId = ?",
            "UPDATE Verificaciones SET UsuarioId = NULL WHERE UsuarioId = ?",
            "UPDATE Clientes SET UsuarioId = NULL WHERE UsuarioId = ?",
            "DELETE FROM Usuarios WHERE Id = ?",
        ):
            cursor.execute(consulta, (user_id,))
        conn.commit()

    intentos_fallidos.limpiar(user_id)
    return {"status": "ok"}


@router.put("/admin/api-keys/{api_key_id}/activar")
def activar_api_key(api_key_id: int, admin=Depends(requerir_admin)):
    _exigir_db()
    with obtener_conexion() as (conn, cursor):
        cursor.execute("UPDATE ApiKeys SET Activa = 1 WHERE Id = ?", (api_key_id,))
        if cursor.rowcount == 0:
            raise HTTPException(404, "API key no encontrada")
        conn.commit()
    return {"status": "ok"}