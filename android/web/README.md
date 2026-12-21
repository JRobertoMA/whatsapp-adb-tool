# Interfaz web

Interfaz en el navegador para usar los scripts de `android/` sin terminal:
ver tus chats con estadísticas, exportar la multimedia de uno por fechas y
tipo, importar backups oficiales, y explorar y descargar los resultados.

Está hecha con Flask y Bootstrap 5.3 (por CDN, sin compilar nada). No
reimplementa nada: corre los mismos scripts de `android/` como tareas en
segundo plano y muestra su progreso en vivo. Para saber qué hace cada script,
consulta [../README.md](../README.md).

## Arrancarla

Necesita el entorno de Python del proyecto con Flask instalado. Si todavía
no existe, créalo desde la raíz del repositorio:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r android/web/requirements.txt
```

Con el entorno activo (en VS Code se activa solo en cada terminal nueva; en
otra terminal, `source .venv/bin/activate`):

```bash
cd android/web
export WEB_USER=tu_usuario
export WEB_PASSWORD=una_contraseña_larga
python3 app.py
```

Abre `http://localhost:8081`. Sin `WEB_USER` y `WEB_PASSWORD` la app no
arranca.

La app lanza los scripts de `android/` con el mismo Python con que la
arrancaste, así que todas las tareas corren dentro del entorno.

Por defecto escucha en toda tu red local (`0.0.0.0`), para poder usarla desde
el celular u otra computadora. Si solo la vas a usar en este equipo, arráncala
con `WEB_HOST=127.0.0.1`. Lee [Seguridad](#seguridad) antes de exponerla.

## Primeros pasos

1. Conecta los teléfonos por USB y entra a **Dispositivos**. Indica cuál es el
   **compañero** (rooteado, tiene `msgstore.db`) y cuál el **principal**
   (tiene la multimedia). La asignación se guarda.
2. En **Chats**, pulsa "Sincronizar ahora" para traer `msgstore.db` del
   teléfono compañero.
3. Opcional, pero recomendado: en **Catálogo**, pulsa "Escanear el teléfono
   principal" y "Actualizar referencias de los chats". Con el catálogo, las
   exportaciones son mucho más rápidas.
4. Abre un chat, elige fechas y tipos de archivo, y pulsa "Exportar".

## Páginas

| Página | Qué hace |
|---|---|
| **Chats** | Lista de chats con mensajes, multimedia y fecha del último mensaje. Búsqueda, orden por columna y filtro "solo con multimedia". |
| **Detalle de un chat** | Distribución por tipo de archivo, formulario de exportación con estimación, importación de backup `.txt` y desglose de lo ya descargado por remitente. |
| **Backups .zip** | Organiza el `.zip` de un chat que ya no existe en ningún teléfono. |
| **Catálogo** | Escaneo del teléfono principal y resumen: tamaño por tipo, duplicados, archivos sin mensaje y mensajes sin archivo. |
| **Tareas** | Historial de todo lo que se ha corrido, con su registro. |
| **Dispositivos** | Qué teléfono conectado cumple cada rol. |

Cada tarea muestra su registro en vivo, una barra de progreso y, si falla, el
motivo arriba. Al terminar, "Ver resultado" abre el **explorador**: carpetas
por remitente y tipo, miniaturas de imágenes y stickers, reproductor de audio
y video, y descarga por archivo.

## Seguridad

La interfaz maneja tus mensajes sin cifrar y puede operar los teléfonos
conectados, así que:

- **La contraseña viaja sin cifrar.** La app usa HTTP Basic Auth sobre HTTP
  plano, con el servidor de desarrollo de Flask. Cualquiera en tu red podría
  leer la contraseña. Úsala solo en una red de confianza, con
  `WEB_HOST=127.0.0.1`, o pon HTTPS delante con un proxy como Caddy o nginx.
  La app lo advierte al arrancar.
- **Protección CSRF.** El navegador reenvía la contraseña de Basic Auth sin
  preguntar, así que cualquier página abierta podría disparar una acción.
  Por eso cada formulario lleva un token, y el servidor rechaza cualquier
  POST sin él.
- **Subidas limitadas.** Hay un tamaño máximo (`MAX_UPLOAD_MB`), se valida la
  extensión, y un `.zip` debe ser un zip real. Antes de extraerlo se revisa
  que quepa en disco, y solo se aceptan adjuntos que estén dentro del propio
  zip, para que un `.zip` manipulado no pueda tomar archivos del servidor.
- **El explorador solo sirve los resultados.** Nada fuera de `EXPORTS_DIR` y
  `ZIP_EXPORTS_DIR`; nunca `msgstore.db`, `wa.db` ni el estado de la app.
- **Los documentos se descargan, no se abren.** Cualquier contacto puede
  mandarte un archivo como `factura.html` o un `.svg` con código adentro. Si
  el explorador lo abriera, ese código correría dentro de la app con tu
  sesión. Por eso solo las imágenes, los videos y los audios se ven en el
  navegador; todo lo demás se descarga.
- **Una tarea por teléfono.** Si un teléfono ya está ocupado, la segunda
  tarea se rechaza en vez de competir por `adb`.

## Configuración

Variables de entorno opcionales. Las rutas son relativas a `android/`:

| Variable | Por defecto | Uso |
|---|---|---|
| `WEB_HOST` | `0.0.0.0` | Interfaz de red. `127.0.0.1` para uso solo local. |
| `WEB_PORT` | `8081` | Puerto. |
| `MAX_UPLOAD_MB` | `4096` | Tamaño máximo de un archivo subido. |
| `MSGSTORE_DB` | `msgstore.db` | Base de mensajes. "Sincronizar" escribe en la carpeta de esta ruta. |
| `WA_DB` | `wa.db` | Contactos. Para que "Sincronizar" funcione debe estar en la misma carpeta que `MSGSTORE_DB` y los nombres deben ser `msgstore.db` y `wa.db`; si no, la app lo avisa al arrancar. |
| `MEDIA_CATALOG_DB` | `media_catalog.db` | Catálogo. |
| `EXPORTS_DIR` | `exports/` | Una carpeta por exportación: `<chat>_c<chat_row_id>_<fecha>`, o `<chat>_c<chat_row_id>_backup_<fecha>` para la multimedia histórica. El `chat_row_id` evita que dos chats se mezclen en el detalle cuando su nombre da la misma carpeta (dos "Ana", o nombres sin letras latinas, que quedan como `chat`). Las carpetas de antes, sin `_c<id>`, se siguen reconociendo, salvo las `chat_<fecha>`. |
| `BACKUPS_DIR` | `backups/` | Backups `.txt` subidos. |
| `ZIP_UPLOADS_DIR` | `zip_uploads/` | Backups `.zip` subidos. |
| `ZIP_EXPORTS_DIR` | `zip_exports/` | Resultado de cada `.zip`. |
| `JOBS_DIR` | `web_jobs/` | Historial de tareas. |
| `STATE_FILE` | `web_state.json` | Teléfonos asignados y clave de sesión. |

Todo lo que genera la app está en `.gitignore`.

## Detalles técnicos

- **Cómo corre los scripts.** Cada tarea es un subproceso con su propia
  salida, en vez de importar las funciones: así varias tareas pueden correr
  a la vez sin mezclar sus registros. Corren con `PYTHONUNBUFFERED=1`; sin
  eso, Python acumula la salida en bloques y el registro parece congelado.
- **Cómo elige el teléfono.** Pone `ANDROID_SERIAL` en el entorno de la
  tarea, que es el mecanismo propio de `adb` para apuntar a un teléfono.
- **Historial persistente.** Cada tarea se guarda en `JOBS_DIR` como
  `<id>.json` y `<id>.log`, y sobrevive a un reinicio. Las que estaban
  corriendo quedan como "interrumpida".
- **Barra de progreso.** Aparece cuando un script imprime líneas con el
  formato `[fase i/N]`.
- **Estadísticas en vivo.** Las de Chats se calculan contra `msgstore.db` en
  cada visita, sin depender del catálogo. "Última sincronización" es la
  fecha de modificación de `msgstore.db`.
- **Cambios en los templates.** Flask no los recarga sin modo debug:
  reinicia el servidor después de editarlos.
