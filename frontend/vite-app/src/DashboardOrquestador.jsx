import { useCallback, useEffect, useRef, useState } from "react";
import { procesarTransferencia, historialOrquestador } from "../api";
import { useDeteccionGestoFacial } from "./useDeteccionGestoFacial";
import { obtenerUbicacion } from "./ubicacion";

const FORM_INICIAL = {
  monto: "",
  cuenta_destino: "",
  llamada_activa: false,
  tiempo_desde_deposito_minutos: "",
  datos_copiados: false,
};

const DEBOUNCE_AUTO_ENVIO_MS = 900;

export default function DashboardOrquestador() {
  const [data, setData] = useState([]);
  const [form, setForm] = useState(FORM_INICIAL);
  const [frame, setFrame] = useState(null);
  const [enviando, setEnviando] = useState(false);
  const [ultimoResultado, setUltimoResultado] = useState(null);
  const [ubicacion, setUbicacion] = useState(null);

  const videoRef = useRef(null);
  const [camaraLista, setCamaraLista] = useState(false);

  const yaEnviadoAutoRef = useRef(false);
  const debounceRef = useRef(null);
  const enviandoRef = useRef(false);

  const cargarHistorial = useCallback(() => {
    historialOrquestador()
      .then(setData)
      .catch((error) => {
        console.error("Error cargando historial:", error);
      });
  }, []);

  // Cargar historial y ubicación.
  useEffect(() => {
    cargarHistorial();

    obtenerUbicacion()
      .then(setUbicacion)
      .catch((error) => {
        console.error("Error obteniendo ubicación:", error);
      });
  }, [cargarHistorial]);

  // Inicializar cámara.
  useEffect(() => {
    let streamActivo = null;
    let cancelado = false;

    const iniciarCamara = async () => {
      try {
        if (!navigator.mediaDevices?.getUserMedia) {
          throw new Error("El navegador no permite acceder a la cámara.");
        }

        const stream = await navigator.mediaDevices.getUserMedia({
          video: true,
        });

        streamActivo = stream;

        if (cancelado) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }

        if (videoRef.current) {
          videoRef.current.srcObject = stream;

          videoRef.current.onloadedmetadata = () => {
            setCamaraLista(true);
          };

          await videoRef.current.play();
        }
      } catch (error) {
        console.error("Error iniciando cámara:", error);
        alert("No se pudo iniciar la cámara. Verifica los permisos.");
      }
    };

    iniciarCamara();

    return () => {
      cancelado = true;

      if (streamActivo) {
        streamActivo.getTracks().forEach((track) => track.stop());
      }
    };
  }, []);

  // Capturar fotografía manualmente o mediante detección facial.
  const capturarFoto = useCallback(() => {
    const video = videoRef.current;

    if (
      !video ||
      video.readyState < 2 ||
      !video.videoWidth ||
      !video.videoHeight
    ) {
      console.warn("La cámara todavía no está preparada.");
      return null;
    }

    const canvas = document.createElement("canvas");

    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;

    const contexto = canvas.getContext("2d");

    if (!contexto) {
      console.error("No se pudo preparar la captura.");
      return null;
    }

    contexto.drawImage(
      video,
      0,
      0,
      canvas.width,
      canvas.height
    );

    const imagen = canvas.toDataURL("image/jpeg", 0.90);

    if (!imagen || imagen.length < 1000) {
      console.error("La fotografía capturada no es válida.");
      return null;
    }

    setFrame(imagen);

    return imagen;
  }, []);

  // Detección facial automática.
  const {
    cargandoModelo,
    errorModelo,
    progreso,
  } = useDeteccionGestoFacial({
    videoRef,
    gestoObjetivo: "centro",
    activo: camaraLista && !frame && !enviando,
    onGestoDetectado: capturarFoto,
  });

  // Cambios del formulario.
  const manejarCambio = (campo, valor) => {
    setForm((prev) => ({
      ...prev,
      [campo]: valor,
    }));
  };

  const formCompleto =
    form.monto !== "" &&
    form.cuenta_destino.trim() !== "" &&
    form.tiempo_desde_deposito_minutos !== "" &&
    Number.isFinite(Number(form.monto)) &&
    Number(form.monto) > 0 &&
    Number.isFinite(Number(form.tiempo_desde_deposito_minutos)) &&
    Number(form.tiempo_desde_deposito_minutos) >= 0;

  // Enviar transferencia al backend.
  const procesar = useCallback(async (imagen) => {
    if (
      !imagen ||
      !formCompleto ||
      enviandoRef.current ||
      yaEnviadoAutoRef.current
    ) {
      return;
    }

    clearTimeout(debounceRef.current);

    enviandoRef.current = true;
    yaEnviadoAutoRef.current = true;
    setEnviando(true);

    try {
      const userId = localStorage.getItem("user_id");

      if (!userId || !Number.isInteger(Number(userId))) {
        throw new Error("No se encontró un usuario válido. Inicia sesión nuevamente.");
      }

      const resultado = await procesarTransferencia({
        frame: imagen,
        user_id: parseInt(userId, 10),
        monto: parseFloat(form.monto),
        cuenta_destino: form.cuenta_destino.trim(),
        llamada_activa: form.llamada_activa,
        tiempo_desde_deposito_minutos: parseFloat(
          form.tiempo_desde_deposito_minutos
        ),
        datos_copiados: form.datos_copiados,
        latitud: ubicacion?.latitud ?? null,
        longitud: ubicacion?.longitud ?? null,
      });

      // Si el backend rechazó la petición, no hay veredicto: mostrar el motivo.
      if (!resultado.veredicto) {
        throw new Error(
          typeof resultado.detail === "string"
            ? resultado.detail
            : resultado.error || "Datos inválidos. Revisa el formulario."
        );
      }

      setUltimoResultado(resultado);

      setForm({ ...FORM_INICIAL });
      setFrame(null);

      cargarHistorial();

    } catch (error) {
      console.error("Error procesando transferencia:", error);

      const mensaje =
        error?.response?.data?.detail ||
        error?.message ||
        "No se pudo procesar la transferencia.";

      alert(mensaje);

    } finally {
      enviandoRef.current = false;
      yaEnviadoAutoRef.current = false;
      setEnviando(false);
    }
  }, [form, formCompleto, ubicacion, cargarHistorial]);

  // Autoenvío cuando existe foto y el formulario está completo.
  useEffect(() => {
    if (
      frame &&
      formCompleto &&
      !enviando &&
      !enviandoRef.current &&
      !yaEnviadoAutoRef.current
    ) {
      clearTimeout(debounceRef.current);

      debounceRef.current = setTimeout(() => {
        procesar(frame);
      }, DEBOUNCE_AUTO_ENVIO_MS);
    }

    return () => {
      clearTimeout(debounceRef.current);
    };
  }, [frame, formCompleto, enviando, form, procesar]);

  // Botón único: capturar y procesar inmediatamente.
  const manejarSubmitManual = async (e) => {
    e.preventDefault();

    if (enviandoRef.current) return;

    if (!camaraLista) {
      alert("Espera a que la cámara esté lista.");
      return;
    }

    if (!formCompleto) {
      alert("Completa correctamente los datos de la transferencia.");
      return;
    }

    clearTimeout(debounceRef.current);

    const imagen = capturarFoto();

    if (!imagen) {
      alert("No se pudo capturar la fotografía. Inténtalo nuevamente.");
      return;
    }

    await procesar(imagen);
  };

  return (
    <div className="dashboard-section">
      <h3>
        🧩 Orquestador — Identidad + riesgo en un solo flujo
      </h3>

      <form className="mini-form" onSubmit={manejarSubmitManual}>
        <div className="camara-deteccion-wrap">
          <video
            ref={videoRef}
            autoPlay
            muted
            playsInline
            width="220"
          />

          {!errorModelo && !frame && (
            <div className="barra-progreso-gesto">
              <div
                className="barra-progreso-gesto-relleno"
                style={{ width: `${progreso * 100}%` }}
              />
            </div>
          )}

          {frame && (
            <span className="text-ok">
              ✔ Foto capturada
            </span>
          )}

          {!frame && !errorModelo && !cargandoModelo && (
            <span className="login-subtitle">
              Mira a la cámara — se captura automáticamente.
            </span>
          )}

          {errorModelo && (
            <span className="login-error">
              {errorModelo}
            </span>
          )}

          {!camaraLista && (
            <span className="login-subtitle">
              Iniciando cámara...
            </span>
          )}
        </div>

        <input
          type="number"
          step="0.01"
          min="0.01"
          placeholder="Monto"
          value={form.monto}
          onChange={(e) =>
            manejarCambio("monto", e.target.value)
          }
          required
        />

        <input
          type="text"
          placeholder="Cuenta destino"
          value={form.cuenta_destino}
          onChange={(e) =>
            manejarCambio("cuenta_destino", e.target.value)
          }
          required
        />

        <input
          type="number"
          step="0.1"
          min="0"
          placeholder="Min. desde depósito"
          value={form.tiempo_desde_deposito_minutos}
          onChange={(e) =>
            manejarCambio(
              "tiempo_desde_deposito_minutos",
              e.target.value
            )
          }
          required
        />

        <label className="checkbox-label">
          <input
            type="checkbox"
            checked={form.llamada_activa}
            onChange={(e) =>
              manejarCambio("llamada_activa", e.target.checked)
            }
          />
          Llamada activa
        </label>

        <label className="checkbox-label">
          <input
            type="checkbox"
            checked={form.datos_copiados}
            onChange={(e) =>
              manejarCambio("datos_copiados", e.target.checked)
            }
          />
          Datos copiados
        </label>

        <span className="login-subtitle">
          {ubicacion
            ? `📍 Ubicación capturada (${ubicacion.latitud.toFixed(4)}, ${ubicacion.longitud.toFixed(4)})`
            : "📍 Sin ubicación (permiso no concedido o no disponible)"}
        </span>

        <button
          className="button"
          type="submit"
          disabled={!camaraLista || !formCompleto || enviando}
        >
          {enviando
            ? "Capturando y procesando..."
            : "📸 Capturar y procesar"}
        </button>

        <span className="login-subtitle">
          Al pulsar el botón se captura la fotografía y se envía
          junto con los datos para evaluar la transferencia.
        </span>
      </form>

      {ultimoResultado && (
        <div
          className={`resultado-box ${
            ultimoResultado.veredicto === "APROBADA"
              ? "resultado-ok"
              : "resultado-bad"
          }`}
        >
          <b>Veredicto:</b> {ultimoResultado.veredicto}
          {" — "}
          {ultimoResultado.motivo_principal}
        </div>
      )}

      <div className="resumen-fila">
        <p>
          <strong>Total procesadas:</strong> {data.length}
        </p>

        <p style={{ color: "#4ade80" }}>
          <strong>Aprobadas:</strong>{" "}
          {data.filter((x) => x.veredicto === "APROBADA").length}
        </p>

        <p style={{ color: "#f87171" }}>
          <strong>Rechazadas:</strong>{" "}
          {data.filter((x) => x.veredicto === "RECHAZADA").length}
        </p>
      </div>

      {data.length === 0 ? (
        <p className="dashboard-vacio">
          Sin transferencias procesadas todavía.
        </p>
      ) : (
        <table width="100%">
          <thead>
            <tr>
              <th>Cliente</th>
              <th>Usuario</th>
              <th>Monto</th>
              <th>Cuenta destino</th>
              <th>Veredicto</th>
              <th>Motivo</th>
              <th>Ubicación</th>
              <th>Fecha</th>
            </tr>
          </thead>

          <tbody>
            {data.map((v, i) => (
              <tr key={i}>
                <td>{v.cliente_id ?? "-"}</td>
                <td>{v.user_id}</td>
                <td>${v.monto}</td>
                <td>{v.cuenta_destino}</td>

                <td
                  className={
                    v.veredicto === "APROBADA"
                      ? "text-ok"
                      : "text-bad"
                  }
                >
                  {v.veredicto}
                </td>

                <td>{v.motivo_principal}</td>

                <td>
                  {v.mapa_url ? (
                    <a
                      href={v.mapa_url}
                      target="_blank"
                      rel="noreferrer"
                      className="login-link"
                    >
                      Ver mapa
                    </a>
                  ) : (
                    "-"
                  )}
                </td>

                <td>
                  {v.fecha
                    ? v.fecha.split(".")[0].replace("T", " ")
                    : "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}