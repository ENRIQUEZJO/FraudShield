# FraudShield

Backend unificado que combina dos sistemas antes independientes, ahora
sobre **un solo motor de base de datos: SQL Server**.

- **`modulo_biometria`** (antes VisionSegura) — verificación de identidad por
  reconocimiento facial + anti-spoofing/deepfake.
- **`modulo_antifraude`** (antes sistema-antifraude) — detección de mulas
  bancarias mediante reglas heurísticas + análisis de grafos + ML
  (IsolationForest).
- **`shared/orquestador.py`** — endpoint que combina ambos módulos en un
  solo flujo de transferencia (identidad → riesgo → veredicto).
- **`shared/db.py`** — conexión única a SQL Server, compartida por los tres.

> `modulo_antifraude` usaba PostgreSQL originalmente (y su `seed_data.py`
> usaba SQLite aparte). Todo eso se migró a SQL Server — los archivos
> originales quedaron archivados en `database/legacy_postgresql/` solo
> como referencia histórica, ya no se usan.

Nota de diseño que sigue pendiente (no bloquea las pruebas del MVP): las
tablas `Usuarios` (biometría) y `Clientes` (antifraude) todavía son dos
identidades de usuario separadas, aunque ahora vivan en la misma base de
datos. Unificarlas en una sola entidad de usuario es una decisión aparte,
pospuesta para después de la validación con el banco.

---

## 1. Requisitos previos

- **Python 3.10, 3.11, 3.12 o 3.13** — NO uses Python 3.14: `tensorflow`
  (requerido por `deepface` para el reconocimiento facial) todavía no
  tiene soporte para esa versión y la instalación fallará a medias sin
  avisar claramente por qué.
- Node.js 18+ (para el frontend Vite)
- **SQL Server** corriendo, con el **ODBC Driver 17 for SQL Server**
  instalado en la máquina
- Sin SQL Server disponible, el backend arranca igual — cada módulo cae a
  un respaldo controlado (ver sección 6) en vez de fallar.
- **Conexión a internet la primera vez** que se registre un rostro "difícil"
  (por ejemplo, con la cabeza girada): DeepFace descarga el detector de
  respaldo `retinaface` (~119 MB, se guarda en `~/.deepface/weights`) y
  después queda en caché. Esa primera captura puede tardar bastante.

## 2. Base de datos

Ejecuta el schema único contra tu instancia de SQL Server:

```
database/schema_sqlserver.sql
```

Esto crea la base de datos `FraudShieldDB` con las tablas de los tres
módulos:

| Tabla | Módulo |
|---|---|
| `Usuarios`, `PerfilesFaciales`, `Verificaciones`, `Empresas`, `ApiKeys` | Biometría |
| `Clientes`, `PerfilesFinancieros`, `TelemetriaComportamiento`, `Transferencias` | Antifraude |
| `VerificacionesTransferencia` | Orquestador |

**Registro facial multi-ángulo**: el registro ya no guarda una sola foto —
pide 4 gestos (`centro`, `izquierda`, `derecha`, `arriba`) y guarda un
embedding facial por cada uno en `PerfilesFaciales`. En cada verificación
posterior, se compara el rostro en vivo contra los 4 ángulos guardados y
se toma la mejor coincidencia — más tolerante a variaciones de ángulo/luz
que un solo embedding, y más difícil de burlar con una sola foto estática.
La columna `Usuarios.FaceEncoding` queda en la tabla solo por compatibilidad
con filas antiguas; el código ya no escribe ahí.

**Detección de rostro con detectores de respaldo**: `get_encoding()` en
`modulo_biometria/services/face_engine.py` prueba tres detectores de
DeepFace en orden — `opencv` (rápido, pero solo reconoce bien rostros casi
de frente), `retinaface` y `mtcnn` (ambos detectan rostros girados). Solo
pasa al siguiente si el anterior no encuentra rostro, así que el caso
normal (rostro de frente) sigue igual de rápido. Esto es lo que permite
que el gesto `izquierda` del registro sea reconocido por el backend. La
lista está en la constante `DETECTORES`, justo encima de `get_encoding`.
Cuando se usa un detector de respaldo, la consola del backend imprime
`Rostro detectado con el detector de respaldo '<nombre>'`.

Incluye el trigger de "vaciado rápido en cuenta dormida" (equivalente al
que tenía la versión PostgreSQL original, convertido a T-SQL).

Para cargar datos de prueba (clientes de ejemplo, incluyendo uno con
cuenta dormida para probar el trigger):

```bash
python database/seed_data.py
```

> Si ya habías corrido `schema_sqlserver.sql` antes de una actualización
> (por ejemplo, sin la tabla `PerfilesFaciales`, o con `ApiKeys` creada
> antes de que existiera `Empresas`), puedes volver a correrlo completo
> sin problema — todas las sentencias usan `IF NOT EXISTS`, así que solo
> agrega lo que falta (tablas y columnas, incluida `ApiKeys.EmpresaId`)
> sin tocar tus tablas existentes.

## 3. Backend

```bash
cd FraudShield
python -m venv venv
source venv/bin/activate        # En Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Por defecto, `shared/db.py` se conecta a `DESKTOP-TKPM2HC` / `FraudShieldDB`
con autenticación de Windows (`Trusted_Connection=yes`). Para apuntar a
otro servidor, define las variables de entorno antes de arrancar:

```bash
export FRAUDSHIELD_DB_SERVER=tu_servidor
export FRAUDSHIELD_DB_NAME=FraudShieldDB
```

Levanta el servidor:

```bash
python main.py
```

Esto arranca **una sola app FastAPI** en `http://127.0.0.1:8000` con los
tres grupos de endpoints:

| Prefijo | Módulo | Ejemplos |
|---|---|---|
| `/api/v1/biometria` | VisionSegura | `/login`, `/register`, `/verificar`, `/admin/historial` |
| `/api/v1/transacciones` | sistema-antifraude | `/evaluar`, `/historial` |
| `/api/v1/transferencia` | Orquestador | `/procesar`, `/historial` |

Documentación interactiva (Swagger): viene **apagada por defecto** (en un
servidor expuesto a internet le regalaría un mapa de la API a cualquiera).
Para usarla en tu máquina, arranca el backend con `FRAUDSHIELD_DOCS=1` y
abre `http://127.0.0.1:8000/docs`:

```powershell
$env:FRAUDSHIELD_DOCS = "1"      # Windows (PowerShell)
```
```bash
export FRAUDSHIELD_DOCS=1        # Linux / macOS
```

## 4. Configuración de producción (pool de conexiones, CORS, API keys)

**Pool de conexiones (soporta muchos usuarios/instituciones a la vez):**
`shared/db.py` ya no usa una sola conexión compartida — abre un grupo de
conexiones de antemano (por defecto 20) y las presta a cada petición que
las necesita, devolviéndolas al terminar. Configurable:

```bash
export FRAUDSHIELD_DB_POOL_SIZE=30       # cuántas conexiones mantener abiertas
export FRAUDSHIELD_DB_POOL_TIMEOUT=10    # segundos a esperar por una conexión libre antes de fallar
```

Si ves el error "El pool de conexiones está agotado" seguido en los
logs, es señal de que `FRAUDSHIELD_DB_POOL_SIZE` se quedó corto para el
tráfico real — súbelo. Se probó con 20-30 peticiones HTTP concurrentes
reales contra la app completa, todas exitosas y sin colisiones.

**Reconexión automática:** un hilo en segundo plano revisa cada 30
segundos (configurable) si SQL Server está disponible. Si el servidor
estaba caído cuando arrancó el backend y luego se levanta, el pool se
reconstruye solo — no hace falta reiniciar el proceso. Si el servidor
se cae DESPUÉS de haber arrancado bien, el mismo hilo lo detecta (tras
3 fallos seguidos, para no reaccionar de más a un timeout suelto de
red) y marca la base de datos como no disponible hasta que vuelva a
responder. Configurable:

```bash
export FRAUDSHIELD_DB_RECONNECT_SEGUNDOS=30   # cada cuánto revisa si SQL Server sigue disponible
```

Probado en este entorno con un servidor simulado: caída al arrancar →
recuperación automática, caída en pleno funcionamiento (con peticiones
en curso) → recuperación automática, sin corromper el pool ni perder
ninguna petición que ya estaba usando una conexión al momento de la caída.

**Clave secreta de los tokens de sesión (JWT):**

```bash
export VISIONSEGURA_SECRET_KEY=una_clave_larga_y_aleatoria
```

Si no se define, el backend usa una clave por defecto escrita en el código
— cualquiera que la conozca podría fabricar un token de administrador.
**Defínela siempre antes de exponer el backend fuera de tu máquina**
(túnel, servidor, etc.). Genera una con
`python -c "import secrets; print(secrets.token_hex(32))"`. Al cambiarla
se invalidan las sesiones abiertas y hay que iniciar sesión de nuevo.

**Regla de decisión de la verificación facial y calibración del umbral:**

La verificación tiene solo dos resultados: `APROBADO` si es una persona real
**y** la similitud con el rostro registrado es `>=` al umbral; `FRAUDE` en
cualquier otro caso. El umbral vale `0.60` por defecto (un punto de partida
razonable para Facenet), pero el valor correcto depende de tus cámaras y
usuarios. Para medirlo con fotos reales:

```bash
python tools/calibrar_umbral.py --fotos fotos
```

El script (ver las instrucciones al inicio de `tools/calibrar_umbral.py`)
calcula cuántos impostores aprobaría (FAR) y cuántos usuarios legítimos
rechazaría (FRR) con cada umbral, recomienda uno según la meta de FAR que
elijas, y mide la latencia. Para aplicar el valor elegido, sin tocar el código:

```bash
export FRAUDSHIELD_UMBRAL_SIMILITUD=0.55   # Windows: $env:FRAUDSHIELD_UMBRAL_SIMILITUD = "0.55"
```

> Las fotos son datos biométricos: pide permiso, guárdalas solo en tu equipo y
> agrega `fotos/` y `ataques/` a tu `.gitignore`.

**Otras variables de seguridad** (valores por defecto entre paréntesis):

| Variable | Qué hace |
|---|---|
| `FRAUDSHIELD_DOCS` (apagado) | `1` activa `/docs`, `/redoc` y `/openapi.json`. |
| `FRAUDSHIELD_MAX_BODY_MB` (10) | Tamaño máximo del cuerpo de una petición; más grande responde `413`. |
| `FRAUDSHIELD_MAX_FALLOS_VERIFICACION` (5) | Verificaciones fallidas seguidas antes de bloquear temporalmente al usuario. |
| `FRAUDSHIELD_VENTANA_FALLOS_SEGUNDOS` (600) | Ventana de tiempo (y duración máxima del bloqueo) del límite anterior. |
| `FRAUDSHIELD_UMBRAL_SIMILITUD` (0.60) | Similitud mínima para aprobar. |
| `FRAUDSHIELD_GUARDAR_EVIDENCIA` (1) | `0` apaga el guardado de la foto de los intentos rechazados. |
| `FRAUDSHIELD_DIAS_EVIDENCIA` (30) | Días que se conservan esas fotos antes de borrarse solas; `0` = no se borran automáticamente. |

**Evidencia de intentos rechazados:** cuando una verificación es `FRAUDE` y se
detectó un rostro, el backend guarda la foto en la tabla `EvidenciaIntentos`
(junto con la cuenta a la que se intentaba entrar, la similitud y si el
anti-spoofing la consideró real). Un admin la ve en el panel de administración,
pestaña **Intentos rechazados**, donde también puede borrarla a mano. Son datos
sensibles: solo los admins pueden verlas, se borran solas pasado el plazo, y se
pueden apagar por completo. Antes de usarlo con una institución real, consulta
con un abogado su política de datos personales (Ley 172-13 en República
Dominicana) y avisa a los usuarios que se guardan imágenes de los intentos
rechazados durante un tiempo limitado. Para producción con un banco, esas
fotos deberían estar además cifradas en reposo. Si la base de datos ya existía,
vuelve a ejecutar `database/schema_sqlserver.sql` para crear la tabla nueva.

Tras `FRAUDSHIELD_MAX_FALLOS_VERIFICACION` fallos seguidos, el backend responde
`429` a las verificaciones de ese usuario sin procesar la foto, y una
verificación aprobada borra los fallos. Los contadores viven en memoria de cada
proceso (con varias réplicas, cada una cuenta por separado).

**CORS restringido a la URL real del frontend:**

```bash
export FRAUDSHIELD_FRONTEND_URLS=https://app.tubanco.com,https://admin.tubanco.com
```

Sin esta variable, el backend usa `http://localhost:5173` (donde corre
Vite en desarrollo) y muestra una advertencia en los logs — no la dejes
así en un despliegue real.

**API Keys (integraciones de otros bancos/instituciones):**
Desde el panel de admin (pestaña "API Keys") se pueden generar
credenciales para que un sistema externo llame directamente a los
endpoints de evaluación de riesgo (`POST /api/v1/transacciones/evaluar`)
y al flujo completo de identidad+riesgo (`POST
/api/v1/transferencia/procesar`) sin pasar por el login de un usuario —
pensado para que un banco afiliado integre sus propios sistemas. La key
se muestra **una sola vez** al crearla (solo se guarda su hash, nunca
la key en texto plano — igual que con las contraseñas). Uso desde un
sistema externo:

```bash
curl -X POST https://tu-servidor/api/v1/transacciones/evaluar \
  -H "X-API-Key: la_key_generada" \
  -H "Content-Type: application/json" \
  -d '{"cliente_id": 1, "monto": 3000, "cuenta_destino": "ACC1", "llamada_activa": false, "tiempo_desde_deposito_minutos": 120}'
```

Ambos endpoints también siguen aceptando el login normal (JWT) — sirve
cualquiera de los dos. **Guía completa de integración para el equipo
técnico de un banco: [`docs/GUIA_INTEGRACION.md`](docs/GUIA_INTEGRACION.md)**
— incluye diagramas, ejemplos de código en Python/Node/cURL, manejo de
errores, y la regla de seguridad más importante (la API key nunca va
dentro de la app móvil).

**Límite de peticiones por segundo (rate limiting), para que ninguna
integración sature el sistema:**
Cada institución (cada API key) tiene su propia cuota de peticiones por
segundo, configurable desde el panel de admin (columna `LimiteRPS`) —
así un banco pequeño y uno grande no compiten por la misma cuota, y un
uso descontrolado de una integración no afecta a las demás. Además:
- `/login` y `/register` tienen límites fijos por IP (protección contra
  fuerza bruta y abuso), independientes de las API keys.
- Un usuario normal de la app tiene su propio límite generoso pero
  acotado (`FRAUDSHIELD_RATE_LIMIT_USUARIO`, por defecto 10/segundo).
- Al superar el límite, se responde `429` con un mensaje claro y el
  detalle de qué cuota se excedió.

Se probó en este entorno: dos "instituciones" con límites distintos
(2/segundo vs. 100/segundo) bloqueadas de forma completamente
independiente, cada una respetando su propia cuota.

> Nota técnica: el conteo de peticiones vive en la memoria de cada
> instancia del backend — si corres varias réplicas (ver sección de
> despliegue), el límite efectivo total puede ser hasta N×límite entre
> N réplicas. Para un límite exacto y global se puede pasar a un
> almacén compartido (Redis) cambiando una sola línea en
> `shared/rate_limiting.py` — documentado ahí mismo.

**Motor de grafos y de Machine Learning con datos reales:**
Antes usaban datos de ejemplo fijos. Ahora:
- El análisis de grafos (`graph_analyzer.py`) construye la red de
  transferencias a partir de la tabla `Transferencias` real, y se
  refresca cada 5 minutos (`FRAUDSHIELD_GRAPH_REFRESH_SEGUNDOS`).
- El modelo de ML (`model.py`) se reentrena cada 30 minutos
  (`FRAUDSHIELD_ML_RETRAIN_SEGUNDOS`) con las transacciones reales
  marcadas como `APROBADA` — mientras haya menos de 30 transacciones
  reales en la base de datos, sigue usando el modelo sintético de
  ejemplo, para que el sistema funcione desde el primer día sin esperar
  semanas a acumular historial.

Se probó todo el flujo (grafo detectando una cuenta recolectora real,
modelo de ML aprendiendo un patrón real y detectando una anomalía) con
una base de datos simulada en este entorno — sin SQL Server real
disponible aquí, pero la lógica quedó verificada de punta a punta.

**Despliegue en producción — Docker, HTTPS, y escalar a varios
servidores backend:** guía completa en
[`docs/DESPLIEGUE.md`](docs/DESPLIEGUE.md), con `Dockerfile`,
`docker-compose.yml`, y configuración de `nginx` ya incluidos en el
proyecto (balanceo de carga entre réplicas del backend, terminación de
HTTPS, y sirve el frontend). Incluye la matemática de cuántas réplicas
puedes correr según el límite de conexiones de tu SQL Server.

> ⚠️ Los archivos de Docker se revisaron cuidadosamente línea por línea,
> pero **no se pudieron construir ni correr de verdad** en el entorno
> donde se escribieron (sin Docker disponible ahí) — pruébalos en tu
> propia máquina antes de confiar en ellos para producción.

## 5. Pantalla de administración: revisión manual

Pestaña "Revisar verificaciones" del panel de admin: lista los casos
marcados como `REVISION_MANUAL` para que un humano decida — con botones
Aprobar/Rechazar que llaman a `POST /admin/accionar`. Por defecto
muestra solo los pendientes; hay un filtro para ver el historial completo.

> Con la regla de decisión actual (ver sección 4), la verificación facial solo
> produce `APROBADO` o `FRAUDE`, así que esta pestaña ya no recibe casos nuevos
> de biometría; sigue sirviendo para el historial y para registros antiguos.

## 6. Frontend — página única (perfil + dashboard de los 3 módulos)

```bash
cd FraudShield/frontend/vite-app
npm install
npm run dev
```

Ya está configurado (`api.js`) para apuntar al backend en
`http://127.0.0.1:8000`, así que solo necesita que este esté corriendo en
paralelo.

**Captura automática de gestos en el registro:** usa `@mediapipe/tasks-vision`
(FaceLandmarker) para detectar hacia dónde está girada tu cabeza en tiempo
real y capturar sola cuando coincide con el gesto pedido (sostenida ~0.7
segundos, con una barra de progreso visual). El modelo se descarga desde
un CDN de Google la primera vez que abres el registro (tarda unos
segundos, requiere internet). Si el detector no carga o falla por
cualquier razón, queda un botón de "Capturar manualmente" como respaldo
para no bloquear el registro.

> **Calibración con cámara real:** esta detección se probó con una cámara
> real y se corrigieron dos cosas. (1) Las constantes `MEJILLA_IZQ` y
> `MEJILLA_DER` deben apuntar a puntos distintos del rostro (234 y 454): si
> son iguales, el ancho de la cara da 0 y el `yaw` se queda fijo en 0.50, así
> que ningún giro se detecta. (2) El rango de `izquierda` se bajó a `yaw`
> 0.60–0.75 (antes llegaba a 0.85, un giro casi de perfil que el backend no
> reconocía como rostro). Los rangos están en `RANGOS_GESTOS` en
> `useDeteccionGestoFacial.js`, comentados para que sea fácil ajustarlos.
>
> **Al registrarse:** gira la cabeza solo hasta la mitad — la nariz apunta
> hacia el lado, pero todavía se ven los dos ojos. Un perfil completo no
> pasa. Evita el botón "Capturar manualmente" con giros extremos: no valida
> el ángulo, y el backend rechazará la foto con "No se detectó rostro en la
> foto de '<gesto>'".

Es **una sola página** (React SPA) con:

- **Login** — con email y contraseña, usando un usuario ya registrado.
- **Mi Perfil** — nombre, rol e ID del usuario autenticado, con botón de
  cerrar sesión.
- **Registro** — captura guiada de 4 ángulos del rostro (automática, con
  respaldo manual).
- **Verificación** — detecta el rostro y verifica automáticamente en
  cuanto lo tienes centrado frente a la cámara, sin necesidad de dar
  clic; queda un botón "Verificar manualmente" como respaldo.
- **Dashboard** — con tres pestañas internas:
  - *VisionSegura*: historial de verificaciones de identidad.
  - *Sistema Antifraude*: formulario para evaluar una transacción de
    prueba — se evalúa sola en cuanto llenas todos los campos (con un
    pequeño margen de espera por si sigues escribiendo), con botón
    "Evaluar manualmente" como respaldo. Historial de evaluaciones.
  - *Orquestador*: la cámara captura la foto sola (igual que en
    Verificación) y, en cuanto también llenaste los datos de la
    transacción, procesa el flujo completo automáticamente — con botón
    "Procesar manualmente" como respaldo. Historial de veredictos
    combinados.
- **Administración** — solo visible si el usuario tiene rol `admin`
  (guardado en `localStorage.rol` al iniciar sesión — si cambias el rol en
  la base de datos, cierra sesión y vuelve a entrar). Seis pestañas:
  - *Usuarios*: lista todos los usuarios registrados (nombre, email,
    documento, rol, cuántos ángulos faciales tiene guardados) con un
    selector por fila para asignarlo a una empresa.
  - *Empresas*: crear nuevas empresas/grupos y ver cuántos usuarios
    tiene cada una.
  - *Registrar usuario*: el mismo flujo de registro con captura
    automática de 4 ángulos, pero con un selector de empresa adicional
    — para que un admin dé de alta usuarios directamente sin que se
    autorregistren.
  - *Intentos rechazados*: fotos de quienes intentaron verificarse y fueron
    rechazados, para ver quién era (ver sección 4); permite borrarlas.
  - *Revisar verificaciones*: casos en `REVISION_MANUAL` para aprobar o
    rechazar a mano (ver sección 5; la verificación facial actual ya no
    produce nuevos casos).
  - *API Keys*: generar la credencial de un banco o institución (asociada a
    una empresa y con su propio límite de peticiones por segundo), cambiar
    ese límite y revocarla. La key se muestra una sola vez al crearla (ver
    sección 4).

> Para tener tu primer usuario admin, regístrate normalmente y luego
> ejecuta en SQL Server: `UPDATE Usuarios SET Rol = 'admin' WHERE Email
> = 'tu@email.com'` (este comando ya está comentado al final de
> `database/schema_sqlserver.sql`).

> ⚠️ El auto-envío de los formularios (Sistema Antifraude y Orquestador)
> usa un pequeño margen de espera (~0.9s) después del último campo
> llenado antes de disparar, para no enviar a mitad de que escribes. No
> se pudo probar en un navegador real qué tan cómodo se siente ese
> tiempo de espera — si se siente muy apurado o muy lento, es el valor
> `DEBOUNCE_AUTO_ENVIO_MS` al inicio de cada archivo.

## 7. Frontend — pantalla de transferencia (sistema-antifraude, independiente)

Es un HTML estático, sin build tool. Ábrelo directamente en el navegador:

```
FraudShield/frontend/assets/transfer_screen.html
```

Ya apunta a `http://localhost:8000/api/v1/transacciones/evaluar`, así que
solo necesita el backend corriendo.

## 8. Comportamiento sin SQL Server disponible

Cada módulo maneja la ausencia de base de datos de forma distinta según
qué tan crítica sea para su función:

- **Biometría**: el registro/login/verificación requieren la tabla
  `Usuarios` — sin conexión, esos endpoints devuelven un error controlado
  (`"Sin conexión DB"`), pero el resto de la app sigue funcionando.
- **Antifraude y Orquestador**: el motor de scoring y el flujo de
  identidad+riesgo funcionan igual (no dependen de la base de datos para
  calcular), pero el **historial** cae a una lista en memoria del proceso
  en vez de leer/escribir en SQL Server. Se pierde al reiniciar el
  servidor — suficiente para probar funcionamiento, no para producción.

## 9. Ubicación geográfica de las transacciones

Las pantallas de **Sistema Antifraude** y **Orquestador** piden la
ubicación del navegador (`navigator.geolocation`) al entrar, y la envían
junto con cada evaluación/transferencia. Se guarda en las columnas
`Latitud`/`Longitud` de `Transferencias` y `VerificacionesTransferencia`,
y aparece en el historial como un enlace "Ver mapa" que abre el punto
exacto en Google Maps.

**Importante — esto requiere permiso explícito del navegador**: el
navegador muestra un popup nativo pidiendo permiso de ubicación, que el
usuario puede negar. Si lo niega, no hay forma de saltarse eso (es una
protección de privacidad del navegador, no una limitación de este
código) — la transacción sigue funcionando igual, simplemente queda sin
ubicación registrada (columna en `NULL`, "-" en vez de "Ver mapa" en el
historial).

> ⚠️ No se pudo probar el flujo completo de geolocalización con un
> navegador real en el entorno donde se hizo este cambio (sin
> interfaz gráfica disponible) — se verificó la lógica del backend de
> punta a punta (guardar, leer, generar el link de mapa) y que el
> frontend compila, pero no la experiencia real del popup de permiso ni
> la precisión del GPS/red en un dispositivo real.

## 10. Revisión completa de código (correcciones aplicadas)

Se hizo una revisión de todo el proyecto, archivo por archivo, agregando
comentarios explicativos y corrigiendo varios problemas reales que se
encontraron en el proceso:

**Corregidos:**
- 🔴 **Control de acceso (IDOR)**: `GET /verificaciones/{user_id}` y
  `GET /transferencia/historial` permitían que cualquier usuario
  logueado leyera el historial de OTRO usuario cambiando el ID en la
  URL. Ahora se valida que solo puedas ver el tuyo (o cualquiera, si
  eres admin).
- 🔴 **Suplantación de identidad en el orquestador**: `POST
  /transferencia/procesar` no validaba que el `user_id` del cuerpo de
  la petición coincidiera con el usuario del token — un usuario
  logueado podía intentar procesar una transferencia "como" otra
  persona. Ahora se rechaza con 403 si no coincide.
- 🔴 **Endpoints sin autenticación**: `POST /transacciones/evaluar` y
  `GET /transacciones/historial` no exigían estar logueado (a
  diferencia de todo lo demás en la app). Ahora sí lo exigen.
- 🟡 **Bug de UX en Registro**: al completar los 4 ángulos y luego hacer
  clic en una miniatura para repetir una captura, la pantalla de cámara
  no volvía a aparecer (quedaba "atascado" mostrando "✔ completado").
  Corregido.
- Comentario desactualizado en `modulo_biometria/router.py` que seguía
  mencionando PostgreSQL (ya migrado a SQL Server hace varias iteraciones).
- Varios endpoints sin el chequeo de "sin conexión DB" (dejaban un
  error genérico feo en vez de un mensaje claro).

**Limitaciones que se documentaron en esa revisión y que ya se
resolvieron** (cada una tiene su sección con el detalle):
- Grafos y ML con datos de ejemplo fijos → ya usan las transferencias
  reales de la tabla `Transferencias`; el modelo de ML cae al sintético
  mientras haya menos de 30 transacciones reales (sección 4).
- Falta de una pantalla para revisar casos en `REVISION_MANUAL` → pestaña
  "Revisar verificaciones" del panel de admin (sección 5).
- Una sola conexión compartida a SQL Server → pool de conexiones con
  reconexión automática (sección 4).
- CORS abierto a cualquier origen (`*`) → restringido a las URLs de
  `FRAUDSHIELD_FRONTEND_URLS` (sección 4).
- `services/security.py::generar_api_key` sin usar → ahora se usa al crear
  API keys desde el panel de admin (sección 4).

**Sigue vigente:**
- `core/telemetry_parser.py` no lo usa ningún otro archivo — código
  huérfano heredado, no afecta el funcionamiento (ver sección 11).

**Probado de punta a punta en este entorno** (con foto real, TensorFlow/
DeepFace/PyTorch funcionando): registro con validaciones, evaluación de
riesgo con y sin autenticación, verificación facial con anti-spoofing
real, control de acceso del orquestador (bloqueo de suplantación),
y panel de administración. Todo el frontend compila sin errores.

## 11. Pendientes conocidos (no bloquean las pruebas del MVP)

- Unificar la identidad de usuario entre `Usuarios` (biometría) y
  `Clientes` (antifraude) — hoy son dos tablas separadas en la misma base
  de datos.
- Persistencia real de `TelemetriaComportamiento` y `PerfilesFinancieros`
  desde el frontend (hoy solo se cargan vía `seed_data.py`).
- `core/telemetry_parser.py` sigue sin usarse en ningún otro archivo
  (código huérfano heredado, no afecta el funcionamiento).

## 12. Solución de problemas comunes

**`ModuleNotFoundError: No module named 'tensorflow'` al arrancar el backend**
Casi siempre significa que estás usando **Python 3.14**, que `tensorflow`
todavía no soporta. Solución:
1. Instala Python 3.11 (o 3.12/3.13) desde python.org, sin desinstalar el
   3.14 que ya tienes — pueden convivir.
2. Crea el entorno virtual con esa versión específica, por ejemplo:
   ```bash
   py -3.11 -m venv venv
   venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Verifica qué Python estás usando dentro del venv con `python --version`
   antes de instalar — debe decir 3.11.x (o 3.10/3.12/3.13), no 3.14.

**Sigue apareciendo `ModuleNotFoundError: No module named 'tensorflow'` después de crear el entorno virtual**
Casi siempre significa que el entorno virtual **no se activó de verdad** antes de instalar o correr algo — sigues usando el Python global. Cómo confirmarlo:
1. Después de "activar", corre `python --version`. Si sigue mostrando 3.14.x, la activación falló.
2. En **PowerShell** (no CMD), el comando de activación es distinto al que aparece en la mayoría de tutoriales:
   ```powershell
   .\venv\Scripts\Activate.ps1
   ```
   `venv\Scripts\activate` (sin el `.ps1`) es la sintaxis de CMD y puede no funcionar en PowerShell.
3. Si PowerShell bloquea el script con un error de "execution policy":
   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   ```
   y vuelve a activar.
4. Con el entorno activado deberías ver `(venv)` al inicio de la línea de comandos. Instala y corre todo dentro de esa misma terminal — si la cierras o abres una nueva, tienes que activar de nuevo.

**`ERROR: Could not find a version that satisfies the requirement scikit-learn==1.4.1` (o numpy/pandas)**
Esas versiones específicas son de principios de 2024, antes de que existiera Python 3.13, y no tienen instalador (wheel) compilado para esa versión de Python. El `requirements.txt` ya no fija esas versiones a propósito — si ves este error, asegúrate de tener la versión más reciente del archivo (vuelve a descargar el zip si es necesario).

**`Defaulting to user installation because normal site-packages is not writeable` al correr `pip install`**
Es la señal de que el entorno virtual no estaba activado en ese momento — revisa el punto anterior sobre activación en PowerShell antes de instalar de nuevo.

**`"No se detectó rostro"` al registrarte o verificar, aunque la foto se vea bien**
Puede tener tres causas distintas:
1. Resolución de captura muy baja (ya corregida a 640x480 en el frontend).
2. **Bug conocido de `opencv-python==5.0.0.93`**: esa versión viene con la
   carpeta `cv2/data` vacía (sin los archivos `.xml` de detección facial),
   así que aunque todo esté instalado "sin errores", el detector nunca
   encuentra un rostro. El `requirements.txt` ya fija la versión
   `4.10.0.84`, que no tiene este problema — si ves este error, confirma
   con `pip show opencv-python` que tienes la 4.10.0.84 y no la 5.x.
3. **Cabeza demasiado girada** (típico en el gesto `izquierda`, con el
   mensaje "No se detectó rostro en la foto de 'izquierda'"): el detector
   `opencv` casi solo reconoce rostros de frente. El backend ya prueba
   `retinaface` y `mtcnn` como respaldo (ver sección 2); si aun así falla,
   gira menos (solo hasta la mitad) y repite esa captura tocando su
   miniatura. La primera vez que se usa `retinaface` tarda porque descarga
   el modelo (~119 MB) y necesita internet.

Si sigues viendo el error con la versión correcta de opencv-python:
- Asegúrate de tener buena iluminación y el rostro centrado, ocupando buena
  parte del cuadro.
- Revisa la consola del backend (donde corriste `uvicorn`) — imprime el
  motivo exacto por el que DeepFace no pudo detectar el rostro.

**`ModuleNotFoundError` o error de `torch` en `/verificar` o el orquestador**
El módulo de anti-spoofing de DeepFace (detecta si es una persona real o una
foto/pantalla) requiere `torch`, ya incluido en `requirements.txt`. Si lo
agregaste después de tu primer `pip install`, corre `pip install -r
requirements.txt` de nuevo dentro del entorno activado — es una instalación
pesada (varios cientos de MB), así que puede tardar unos minutos.

**`AttributeError: module 'bcrypt' has no attribute '__about__'` / `password cannot be longer than 72 bytes` al registrarte**
`passlib` (no se actualiza desde 2020) espera un atributo interno que
`bcrypt` 4.1+ eliminó. El `requirements.txt` ya fija `bcrypt==4.0.1` para
evitarlo — si ves este error, corre `pip show bcrypt` y confirma que
dice `4.0.1`, no una versión más nueva. Si tienes una más nueva instalada:
```bash
pip install "bcrypt==4.0.1" --force-reinstall
```

**🔴 CRÍTICO — la verificación aprobaba a cualquier persona, no solo a la registrada**
Bug real encontrado y corregido: `calcular_similitud()` en `face_engine.py`
remapeaba la similitud coseno con la fórmula `(coseno+1)/2`, pensando que
así se normalizaba a un rango 0-1. Ese remapeo es matemáticamente
incorrecto para embeddings faciales — dos rostros de personas DISTINTAS
ya dan similitud coseno baja pero positiva (típicamente 0.15-0.35, nunca
cercana a -1), y el remapeo empujaba esos valores por encima del umbral
de aprobación (0.60), aprobando impostores.

**Corregido**: ahora se compara la similitud coseno cruda, siguiendo la
convención de calibración oficial de DeepFace (confirmada en su código
fuente). Se verificó que una misma persona sigue dando similitud ~1.0,
pero **no se pudo probar el caso de una persona distinta siendo
rechazada** en el entorno donde se hizo esta corrección — no había una
segunda foto de rostro real disponible para comparar. Antes de dar esto
por resuelto del todo:
1. Registra un usuario.
2. Intenta verificar con una persona DISTINTA — debe salir "FRAUDE" con
   `coincidencia: false` y una similitud claramente por debajo del umbral.
3. Si sigue aprobando a personas distintas, mide con fotos reales usando
   `tools/calibrar_umbral.py` y sube el umbral con la variable de entorno
   `FRAUDSHIELD_UMBRAL_SIMILITUD` (ver sección 4).

**`429` "Demasiados intentos fallidos" al verificar**
Es el bloqueo temporal tras varias verificaciones fallidas seguidas (5 en 10
minutos por defecto). Espera el tiempo que indica el mensaje, o reinicia el
backend (los contadores viven en memoria) mientras pruebas. Si le pasa a
usuarios legítimos, revisa la luz y la cámara, o calibra el umbral.

**`/docs` responde 404**
La documentación interactiva está apagada por defecto. Arranca el backend
con `FRAUDSHIELD_DOCS=1` (ver sección 3).

**`npm error Missing script: "dev"`**
El proyecto Vite real está en `FraudShield/frontend/vite-app`, no en
`FraudShield/frontend` (esa carpeta solo contiene la pantalla HTML de
`transfer_screen.html`, que no usa npm). Asegúrate de entrar a la
subcarpeta correcta:
```bash
cd FraudShield/frontend/vite-app
npm install
npm run dev
```

**`Invalid column name 'EmpresaId'` (42S22) al registrarte o en `/admin/api-keys`**
La base de datos se creó con una versión anterior del schema y le faltan
tablas o columnas (por ejemplo, `Usuarios` o `ApiKeys` sin `EmpresaId`, o la
tabla `ApiKeys` sin crear). Solución: vuelve a ejecutar **completo**
`database/schema_sqlserver.sql` contra `FraudShieldDB` (en SSMS: abrir el
archivo y pulsar Execute). Es seguro: solo agrega lo que falta y no borra
datos. Para verificarlo, esta consulta debe devolver una fila para
`Usuarios` y otra para `ApiKeys`:
```sql
USE FraudShieldDB;
GO
SELECT t.name AS Tabla, c.name AS Columna
FROM sys.columns c
JOIN sys.tables t ON t.object_id = c.object_id
WHERE c.name = 'EmpresaId' AND t.name IN ('Usuarios', 'ApiKeys');
```
Confirma también que estás ejecutándolo en el mismo servidor y base a los
que se conecta el backend (`FRAUDSHIELD_DB_SERVER` / `FRAUDSHIELD_DB_NAME`).

**El gesto nunca se detecta: la barra de progreso no avanza**
Para ver qué pasa, agrega temporalmente esta línea en
`useDeteccionGestoFacial.js`, justo debajo de `const pose = calcularPose(...)`,
abre la consola del navegador (F12) y gira la cabeza:
```javascript
console.log("yaw:", pose.yaw.toFixed(2), "pitch:", pose.pitch.toFixed(2));
```
- Si el `yaw` se queda siempre en **0.50**, revisa que `MEJILLA_IZQ = 234` y
  `MEJILLA_DER = 454` (deben ser distintos).
- Si el `yaw` pasa de **0.75** al girar a la izquierda, giraste demasiado:
  gira solo hasta la mitad (el rango válido es 0.60–0.75).
- Si baja de 0.40 al girar hacia el lado equivocado, los rangos de izquierda
  y derecha están al revés para tu cámara.

Borra el `console.log` al terminar: imprime cientos de líneas por segundo.