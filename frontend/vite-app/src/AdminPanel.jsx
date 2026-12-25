import { useEffect, useState } from "react";

import AdminUsuarios from "./AdminUsuarios";
import AdminEmpresas from "./AdminEmpresas";
import AdminRevision from "./AdminRevision";
import AdminApiKeys from "./AdminApiKeys";
import AdminEvidencia from "./AdminEvidencia";
import Registro from "./Registro";

import { adminListarEmpresas } from "../api";

const TABS_ADMIN = [
  { id: "usuarios", label: "Usuarios" },
  { id: "empresas", label: "Empresas" },
  { id: "registrar", label: "Registrar usuario" },
  { id: "revision", label: "Revisar verificaciones" },
  { id: "apikeys", label: "API Keys" },
  { id: "evidencia", label: "Intentos rechazados" },
];

const TABS_ADMIN_EMPRESA = [
  { id: "usuarios", label: "Usuarios de mi empresa" },
  { id: "registrar", label: "Registrar usuario" },
  { id: "evidencia", label: "Intentos rechazados" },
];

export default function AdminPanel({ rol }) {
  // Sin rol conocido no se asume "admin".
  const rolActual = rol || localStorage.getItem("rol");

  const esAdminEmpresa = rolActual === "admin_empresa";
  const esAdminGeneral = rolActual === "admin";

  const [tab, setTab] = useState("usuarios");
  const [empresas, setEmpresas] = useState([]);
  const [recargarSenal, setRecargarSenal] = useState(0);

  // Cargar empresas únicamente para el administrador general.
  const cargarEmpresas = async () => {
    if (!esAdminGeneral) return;

    try {
      const resultado = await adminListarEmpresas();
      setEmpresas(Array.isArray(resultado) ? resultado : []);
    } catch (error) {
      console.error("Error cargando empresas:", error);
      setEmpresas([]);
    }
  };

  useEffect(() => {
    cargarEmpresas();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Después de registrar un usuario, regresar a la lista.
  const alRegistrarOk = () => {
    setTab("usuarios");
    setRecargarSenal((n) => n + 1);
  };

  if (!esAdminGeneral && !esAdminEmpresa) return null;

  const tabs = esAdminEmpresa ? TABS_ADMIN_EMPRESA : TABS_ADMIN;

  return (
    <div className="card">
      <h2 style={{ marginTop: 0 }}>
        {esAdminEmpresa
          ? "Administración de mi empresa"
          : "Panel de Administración"}
      </h2>

      <p className="dashboard-subtitle">
        {esAdminEmpresa
          ? "Gestiona los usuarios pertenecientes a tu institución y consulta sus evidencias."
          : "Gestiona usuarios, empresas, verificaciones, integraciones y evidencias."}
      </p>

      <div className="dashboard-tabs">
        {tabs.map((t) => (
          <button
            key={t.id}
            className={`dashboard-tab ${
              tab === t.id ? "dashboard-tab-activo" : ""
            }`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* USUARIOS */}
      {tab === "usuarios" && (
        <AdminUsuarios
          recargarSenal={recargarSenal}
          esAdminEmpresa={esAdminEmpresa}
        />
      )}

      {/* EMPRESAS: solamente administrador general */}
      {esAdminGeneral && tab === "empresas" && (
        <AdminEmpresas onCambio={cargarEmpresas} />
      )}

      {/* REGISTRAR USUARIOS */}
      {tab === "registrar" && (
        <Registro
          modoAdmin={true}
          empresas={empresas}
          rolAdmin={rolActual}
          onRegistroOk={alRegistrarOk}
        />
      )}

      {/* REVISIONES: solamente administrador general */}
      {esAdminGeneral && tab === "revision" && <AdminRevision />}

      {/* API KEYS: solamente administrador general */}
      {esAdminGeneral && tab === "apikeys" && <AdminApiKeys />}

      {/* EVIDENCIAS: ambos tipos de administrador */}
      {tab === "evidencia" && <AdminEvidencia />}
    </div>
  );
}