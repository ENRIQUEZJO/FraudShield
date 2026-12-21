import { useEffect, useRef, useState } from "react";
import { obtenerEvidencia, obtenerFotoEvidencia, borrarEvidencia } from "../api";

// Pestaña "Intentos rechazados" del panel de administración.
//
// Lista las verificaciones que el sistema rechazó (FRAUDE, con un rostro
// detectado) y deja ver la foto de quien lo intentó, para saber quién era.
// Solo la ve un admin: el backend exige token de admin en estos endpoints.
//
// Las fotos NO se descargan todas de golpe (pesan 100-200 KB cada una): se
// cargan una por una, al pulsar "Ver foto".

const ORIGEN = {
  verificacion: "Verificación facial",
  transferencia: "Transferencia",
};

export default function AdminEvidencia() {
  const [intentos, setIntentos] = useState([]);
  const [diasRetencion, setDiasRetencion] = useState(null);
  const [cargando, setCargando] = useState(true);
  const [error, setError] = useState("");
  const [fotos, setFotos] = useState({});           // id -> URL temporal de la foto ya cargada
  const [cargandoFotoId, setCargandoFotoId] = useState(null);
  const [borrandoId, setBorrandoId] = useState(null);

  // Guardamos las URLs temporales en una referencia para poder liberarlas
  // (URL.revokeObjectURL) cuando se cierra la pestaña y no gastar memoria.
  const urlsRef = useRef({});

  const cargar = () => {
    setCargando(true);
    setError("");
    obtenerEvidencia(50).then((data) => {
      if (data.error) setError(data.error);
      setIntentos(Array.isArray(data.intentos) ? data.intentos : []);
      setDiasRetencion(data.diasRetencion ?? null);
      setCargando(false);
    });
  };

  useEffect(() => {
    cargar();
    return () => {
      Object.values(urlsRef.current).forEach((u) => URL.revokeObjectURL(u));
    };
  }, []);

  const alternarFoto = async (id) => {
    // Si ya está cargada, un segundo clic la oculta.
    if (fotos[id]) {
      URL.revokeObjectURL(fotos[id]);
      delete urlsRef.current[id];
      setFotos((f) => {
        const copia = { ...f };
        delete copia[id];
        return copia;
      });
      return;
    }
    setCargandoFotoId(id);
    const url = await obtenerFotoEvidencia(id);
    setCargandoFotoId(null);
    if (url) {
      urlsRef.current[id] = url;
      setFotos((f) => ({ ...f, [id]: url }));
    } else {
      setError("No se pudo cargar la foto.");
    }
  };

  const borrar = async (id) => {
    if (!window.confirm("¿Borrar esta evidencia? No se puede deshacer.")) return;
    setBorrandoId(id);
    const res = await borrarEvidencia(id);
    setBorrandoId(null);
    if (res && res.success) {
      if (urlsRef.current[id]) {
        URL.revokeObjectURL(urlsRef.current[id]);
        delete urlsRef.current[id];
      }
      cargar();
    } else {
      setError("No se pudo borrar la evidencia.");
    }
  };

  // Una pista para el que revisa: qué sugiere cada combinación.
  const pista = (v) => {
    if (v.esReal === false) return "⚠️ El anti-spoofing sospecha de una foto, pantalla o máscara.";
    if (v.similitud !== null && v.similitud < 0.5) return "Rostro real que NO se parece al registrado: probablemente otra persona.";
    return "";
  };

  return (
    <div>
      <p className="dashboard-subtitle">
        Foto de quien intentó verificarse y fue rechazado, para ver quién era.
        {diasRetencion
          ? ` Se borran solas a los ${diasRetencion} días.`
          : " No se borran automáticamente."}
      </p>
      <p className="login-subtitle">
        Son datos sensibles (rostros de personas, incluidos usuarios legítimos que
        fallaron por mala luz o por la cámara): úsalas solo para revisar el caso y
        borra las que ya no hagan falta.
      </p>

      {error && <p className="text-bad">{error}</p>}

      {cargando ? (
        <p className="dashboard-vacio">Cargando...</p>
      ) : intentos.length === 0 ? (
        <p className="dashboard-vacio">No hay intentos rechazados guardados. 🎉</p>
      ) : (
        <table width="100%">
          <thead>
            <tr>
              <th>Fecha</th>
              <th>Intentó entrar a la cuenta de</th>
              <th>Origen</th>
              <th>Similitud</th>
              <th>¿Persona real?</th>
              <th>Foto</th>
              <th>Acción</th>
            </tr>
          </thead>
          <tbody>
            {intentos.map((v) => (
              <tr key={v.id}>
                <td>{v.fecha ? v.fecha.split(".")[0].replace("T", " ") : "-"}</td>
                <td>{v.usuarioNombre}</td>
                <td>{ORIGEN[v.origen] || v.origen}</td>
                <td>{v.similitud === null ? "-" : v.similitud}</td>
                <td className={v.esReal === false ? "text-bad" : ""} title={pista(v)}>
                  {v.esReal === null ? "-" : v.esReal ? "Sí" : "⚠️ No"}
                </td>
                <td>
                  {fotos[v.id] ? (
                    <div>
                      <img
                        src={fotos[v.id]}
                        alt={`Intento rechazado ${v.id}`}
                        style={{ width: 160, borderRadius: 8, display: "block", marginBottom: 6 }}
                      />
                      <button
                        className="button"
                        style={{ padding: "4px 10px", fontSize: 12 }}
                        onClick={() => alternarFoto(v.id)}
                      >
                        Ocultar
                      </button>
                    </div>
                  ) : (
                    <button
                      className="button"
                      style={{ padding: "6px 12px", fontSize: 13 }}
                      disabled={cargandoFotoId === v.id}
                      onClick={() => alternarFoto(v.id)}
                    >
                      {cargandoFotoId === v.id ? "Cargando..." : "Ver foto"}
                    </button>
                  )}
                  {pista(v) && (
                    <div className="login-subtitle" style={{ marginTop: 6, maxWidth: 220 }}>
                      {pista(v)}
                    </div>
                  )}
                </td>
                <td>
                  <button
                    className="button button-danger"
                    style={{ padding: "6px 12px", fontSize: 13 }}
                    disabled={borrandoId === v.id}
                    onClick={() => borrar(v.id)}
                  >
                    🗑 Borrar
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}