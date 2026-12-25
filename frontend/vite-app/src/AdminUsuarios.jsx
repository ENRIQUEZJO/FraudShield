import { useEffect, useState } from "react";
import {
  adminListarUsuarios,
  adminListarEmpresas,
  adminAsignarEmpresa,
  adminDesbloquearUsuario,
  adminEstadosUsuarios,
  adminEditarUsuario,
  adminCambiarEstadoUsuario,
  adminEliminarUsuario,
} from "../api";

const NOMBRES_ROL = {
  user: "Usuario",
  admin: "Administrador general",
  admin_empresa: "Administrador de empresa",
};

export default function AdminUsuarios({ recargarSenal, esAdminEmpresa = false }) {
  const [usuarios, setUsuarios] = useState([]);
  const [empresas, setEmpresas] = useState([]);
  const [estados, setEstados] = useState({});
  const [cargando, setCargando] = useState(true);
  const [error, setError] = useState("");
  const [editando, setEditando] = useState(null); // usuario que se está editando
  const miId = Number(localStorage.getItem("user_id"));

  const cargar = async () => {
    // El administrador de empresa no consulta datos globales.
    const [u, e, s] = await Promise.all([
      adminListarUsuarios(),
      esAdminEmpresa ? [] : adminListarEmpresas(),
      esAdminEmpresa ? {} : adminEstadosUsuarios(),
    ]);
    setUsuarios(Array.isArray(u) ? u : []);
    setEmpresas(Array.isArray(e) ? e : []);
    if (s.status === "error") setError(s.message);
    else setEstados(s);
    setCargando(false);
  };

  useEffect(() => {
    cargar();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [recargarSenal, esAdminEmpresa]);

  // Ejecuta una acción, muestra el error si falla y recarga la tabla.
  const ejecutar = async (accion) => {
    setError("");
    const res = await accion();
    if (res.status !== "ok") {
      setError(res.message || "No se pudo completar la acción");
      return false;
    }
    await cargar();
    return true;
  };

  const guardar = async (e) => {
    e.preventDefault();
    const { id, nombre, email, rol, password } = editando;
    const ok = await ejecutar(() =>
      adminEditarUsuario(id, { nombre, email, rol, password: password || null })
    );
    if (ok) setEditando(null);
  };

  const eliminar = (u) => {
    const escrito = window.prompt(
      `Eliminar a ${u.nombre} es PERMANENTE.\nEscribe su correo (${u.email}) para confirmar:`
    );
    if (escrito === null) return;
    ejecutar(() => adminEliminarUsuario(u.id, escrito));
  };

  const campo = (nombre) => ({
    value: editando[nombre],
    onChange: (e) => setEditando({ ...editando, [nombre]: e.target.value }),
  });

  if (cargando) return <p className="dashboard-vacio">Cargando usuarios...</p>;

  return (
    <div style={{ overflowX: "auto" }}>
      {error && <p className="login-error">{error}</p>}

      {editando && (
        <form className="mini-form" onSubmit={guardar}>
          <input placeholder="Nombre" required {...campo("nombre")} />
          <input type="email" placeholder="Correo" required {...campo("email")} />
          <input
            type="password"
            placeholder="Nueva contraseña (opcional)"
            minLength={8}
            autoComplete="new-password"
            {...campo("password")}
          />
          <select {...campo("rol")} disabled={editando.id === miId}>
            {Object.entries(NOMBRES_ROL).map(([valor, texto]) => (
              <option key={valor} value={valor}>{texto}</option>
            ))}
          </select>
          <button className="button" type="submit">Guardar</button>
          <button className="button button-danger" type="button" onClick={() => setEditando(null)}>
            Cancelar
          </button>
        </form>
      )}

      {usuarios.length === 0 ? (
        <p className="dashboard-vacio">No hay usuarios registrados.</p>
      ) : (
        <table width="100%">
          <thead>
            <tr>
              <th>Nombre</th>
              <th>Email</th>
              <th>Documento</th>
              <th>Rol</th>
              <th>Ángulos faciales</th>
              <th>Empresa</th>
              {!esAdminEmpresa && <th>Asignar empresa</th>}
              <th>Registrado</th>
              {!esAdminEmpresa && <th>Estado</th>}
              {!esAdminEmpresa && <th>Acciones</th>}
            </tr>
          </thead>
          <tbody>
            {usuarios.map((u) => {
              const estado = estados[u.id] || { activo: true, bloqueado: false };
              return (
                <tr key={u.id}>
                  <td>{u.nombre}</td>
                  <td>{u.email}</td>
                  <td>{u.documento}</td>
                  <td>{NOMBRES_ROL[u.rol] || "Usuario"}</td>
                  <td className={u.angulosGuardados >= 4 ? "text-ok" : "text-bad"}>
                    {u.angulosGuardados}/4
                  </td>
                  <td>{u.empresaNombre || "Sin empresa"}</td>
                  {!esAdminEmpresa && (
                    <td>
                      <select
                        value={u.empresaId ?? ""}
                        disabled={u.rol === "admin"}
                        onChange={(e) =>
                          ejecutar(() =>
                            adminAsignarEmpresa(u.id, e.target.value === "" ? null : Number(e.target.value))
                          )
                        }
                      >
                        <option value="">Sin empresa</option>
                        {empresas.map((emp) => (
                          <option key={emp.empresaId} value={emp.empresaId}>{emp.nombre}</option>
                        ))}
                      </select>
                    </td>
                  )}
                  <td>{u.fechaRegistro ? u.fechaRegistro.split(".")[0].replace("T", " ") : "-"}</td>
                  {!esAdminEmpresa && (
                    <td className={estado.activo ? "text-ok" : "text-bad"}>
                      {estado.activo ? "Activo" : "Desactivado"}
                    </td>
                  )}
                  {!esAdminEmpresa && (
                    <td style={{ whiteSpace: "nowrap" }}>
                      <button
                        type="button"
                        onClick={() =>
                          setEditando({ id: u.id, nombre: u.nombre, email: u.email, rol: u.rol || "user", password: "" })
                        }
                      >
                        Editar
                      </button>
                      {estado.bloqueado && (
                        <button type="button" onClick={() => ejecutar(() => adminDesbloquearUsuario(u.id))}>
                          Desbloquear
                        </button>
                      )}
                      {u.id !== miId && (
                        <>
                          <button
                            type="button"
                            onClick={() => ejecutar(() => adminCambiarEstadoUsuario(u.id, !estado.activo))}
                          >
                            {estado.activo ? "Desactivar" : "Activar"}
                          </button>
                          <button type="button" onClick={() => eliminar(u)}>Eliminar</button>
                        </>
                      )}
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </div>
  );
}