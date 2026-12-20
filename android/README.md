# Scripts de extracción

Referencia de cada script de `android/`: qué hace, qué opciones tiene, qué
archivos genera y por qué funciona así. Para una vista general del proyecto,
ve el [README principal](../README.md).

Todos los comandos se corren desde esta carpeta. Si tienes más de un teléfono
conectado, antepone `ANDROID_SERIAL=<serial>` a cada comando que use `adb`
para elegir cuál (el serial sale de `adb devices`).

## Por qué funciona así

- **La base sin cifrar solo está en un teléfono rooteado.** `msgstore.db`
  vive en el espacio privado de WhatsApp. Sin root no se puede leer, y los
  backups del teléfono principal (`.crypt14`/`.crypt15`) están cifrados.
- **Por eso se usa un teléfono compañero.** Vinculado desde Ajustes →
  Dispositivos vinculados, recibe el historial sin cerrar la sesión del
  principal, y con root su `msgstore.db` se lee sin cifrar.
- **La multimedia se recupera del teléfono principal.** El compañero casi
  nunca descarga los archivos; solo guarda su hash SHA-256 y la ruta donde
  el principal los guardó. El principal no necesita root para esto: la
  multimedia está en almacenamiento compartido y `adb pull` basta.
- **Todo se verifica por hash, nunca por nombre.** WhatsApp numera los
  archivos por día (`IMG-20260315-WA0012.jpg`) con un contador compartido
  entre todos los chats, así que el nombre no identifica un archivo.

## Preparación

En el teléfono principal ve a Ajustes de WhatsApp → Dispositivos vinculados
→ Vincular un dispositivo y escanea el código QR desde el WhatsApp del
teléfono rooteado. Elige "vincular", no "verificar con SMS": verificar
cerraría la sesión del principal.

Espera a que sincronice el historial. Abrir el chat que te interesa y
desplazarte hasta el mensaje más antiguo ayuda a que traiga más historia.

En tu computadora, los comandos `python3 ...` de abajo suponen que el entorno
del proyecto (`.venv` en la raíz del repositorio) está activo; ver el
[README principal](../README.md#inicio-rápido).

## 1. Extraer la base: `extract_msgstore.sh`

```bash
./extract_msgstore.sh [carpeta_destino]     # por defecto, la carpeta actual
```

Detiene WhatsApp en el teléfono compañero y trae `msgstore.db` (obligatorio),
su WAL y SHM si existen, y `wa.db` (contactos). Detener la app es necesario:
copiar la base mientras WhatsApp escribe produce el error
`database disk image is malformed`.

Las copias pasan por una carpeta privada en `/data/local/tmp` con permisos
600, a nombre del usuario de `adb`, y se borran al terminar. Nunca pasan por
`/sdcard`, donde cualquier app con permiso de almacenamiento podría leerlas.

## 2. Exportar un chat: `query_chat.py`

```bash
python3 query_chat.py --wa-db wa.db --contact "Ana" \
    --since 2026-01-01 --until 2026-03-31 --out export_ana
```

| Opción | Uso |
|---|---|
| `--contact` | Nombre del contacto; coincidencia parcial, sin distinguir mayúsculas. Necesita `--wa-db`. |
| `--chat-row-id` | Id del chat en `msgstore.db`, si ya lo conoces. Alternativa a `--contact`. |
| `--wa-db` | Contactos. Opcional con `--chat-row-id`, pero sin él los remitentes salen como números en vez de nombres. |
| `--since`, `--until` | Rango de fechas `AAAA-MM-DD`, opcional. Las dos fechas se incluyen completas: `--until 2026-03-31` trae todo el 31 de marzo. |
| `--categories` | Solo ciertos tipos, separados por coma: `imagenes,videos,gifs,stickers,notas_voz,audio,documentos`. |
| `--msgstore` | Ruta de la base. Por defecto `msgstore.db`. |
| `--out` | Carpeta de salida. Por defecto `export`. |

Genera en la carpeta de salida:

- `chat.txt` y `chat.json`: el texto del chat en el rango, con quién mandó
  cada mensaje (`sender`: `Yo` o el nombre del remitente; en grupos, el de
  cada participante).
- `media_index.json`: una entrada por cada archivo referenciado, con su hash,
  su tipo (`category`, calculado en `media_kind.py`) y quién lo mandó
  (`sender`: `Yo` o el nombre del remitente).

Si `--contact` coincide con varios contactos, usa el primero y lo avisa;
en ese caso conviene pasar `--chat-row-id`.

## 3. Recuperar la multimedia: `match_media.py`

Con el teléfono principal conectado:

```bash
python3 match_media.py --media-index export_ana/media_index.json --out export_ana/media
```

| Opción | Uso |
|---|---|
| `--catalog` | Un `media_catalog.db` ya construido (ver abajo). Acelera mucho la búsqueda. |
| `--skip-date-fallback` | Omite la búsqueda por fecha, la fase más lenta. |
| `--whatsapp-root` | Carpeta de WhatsApp en el teléfono, si no es la estándar. |

**Un archivo por contenido, no por mensaje.** Si varios mensajes comparten un
archivo (un sticker reenviado 50 veces, por ejemplo), se baja una sola vez.
Antes de pedir nada al teléfono revisa lo que ya hay en `--out`, así que
puedes correrlo de nuevo sin duplicar ni volver a descargar.

**Organización.** La salida queda como `<remitente>/<tipo>/archivo`:
`Yo/imagenes/`, `Ana/notas_voz/`, etc. Los stickers, y cualquier archivo que
hayan mandado dos personas distintas, van a `Compartido/`, porque no tienen un
solo dueño. Si la carpeta tenía una estructura anterior, los archivos se
reubican sin volver a descargarlos.

**Cómo encuentra cada archivo**, en este orden:

1. **Catálogo** (con `--catalog`): la ruta ya se conoce y se pide directo.
2. **Ruta directa**: la ruta que registró la base (`Media/WhatsApp
   Images/...`). Resuelve la gran mayoría de los casos.
3. **Stickers por hash**: calcula el hash de todos los stickers en el propio
   teléfono y los compara. Hace falta porque un sticker reenviado conserva
   la fecha de su primera descarga en el nombre, no la del mensaje.
4. **Por fecha**: prueba los archivos cuyo nombre tiene la fecha del mensaje
   y verifica cada uno por hash.

Genera junto a `--out`:

- `media_resultado.json`: cada entrada original con `owner` (su carpeta) y
  `saved_as` (dónde quedó el archivo, o `null`).
- `media_faltante.json`: lo que no se encontró. Suele ser multimedia que ni
  el teléfono principal llegó a descargar.

## Opcional: catálogo de toda la multimedia, `build_media_catalog.py`

Construye un catálogo SQLite con **todos** los archivos de WhatsApp del
teléfono principal y **todos** los mensajes con multimedia de
`msgstore.db`, cruzados por hash.

```bash
python3 build_media_catalog.py --scan-device                        # archivos del teléfono principal
python3 build_media_catalog.py --scan-msgstore msgstore.db --wa-db wa.db   # mensajes de todos los chats
python3 build_media_catalog.py --report                              # resumen
```

- `--scan-device` calcula los hashes en el propio teléfono, sin traer los
  archivos. Recorre todo cada vez, así que tarda unos minutos por cada
  decena de miles de archivos.
- `--report` muestra el tamaño por tipo, los archivos duplicados, el
  contenido reenviado y los huérfanos en ambas direcciones: archivos sin
  mensaje, y mensajes cuyo archivo nunca se descargó.
- Los dos escaneos se pueden repetir; actualizan en vez de duplicar. Repetir
  `--scan-device` también quita del catálogo los archivos que ya no están en
  el teléfono, salvo que algún archivo no se haya podido hashear (entonces
  solo actualiza y lo avisa). Si una carpeta no se puede leer, la salta con
  un aviso; si no encuentra ningún archivo, termina con error.
- Por defecto escribe en `media_catalog.db` (`--db` para cambiarlo).

El resultado se puede consultar con cualquier cliente SQLite, por ejemplo:

```sql
SELECT chat_name, datetime, file_path FROM media_refs
WHERE chat_name LIKE '%Ana%' AND datetime >= '2026-01-01';
```

Y `match_media.py --catalog media_catalog.db` lo usa para resolver cada
archivo directo, sin buscarlo.

## Opcional: backup oficial sin multimedia, `parse_whatsapp_backup.py`

El teléfono compañero solo tiene lo que alcanzó a sincronizar, que puede
empezar meses o años después que la conversación real. El backup oficial de
WhatsApp (Ajustes → Chats → Historial de chats → Exportar chat → sin
multimedia, hecho en el teléfono principal) sí trae todo el historial, pero
solo texto: los adjuntos aparecen por nombre, sin hash.

```bash
# Importar el backup
python3 parse_whatsapp_backup.py "Chat de WhatsApp con Ana.txt" \
    --chat-name "Ana" --chat-row-id 42

# Generar un media_index.json con los adjuntos encontrados, y bajarlos
python3 parse_whatsapp_backup.py --export-media-index --chat-row-id 42 --out historico.json
python3 match_media.py --media-index historico.json --out export_ana_historico/media \
    --catalog media_catalog.db
```

- **Cuáles mensajes son tuyos** se detecta solo con `--chat-name`: es el
  remitente que no coincide con el contacto. Si falla, pasa tu nombre o
  emoji exacto con `--me`.
- **Los adjuntos se buscan por nombre** en el catálogo, así que necesita que
  `--scan-device` se haya corrido antes; si no, se detiene con un aviso sin
  crear nada. No usa `adb`.
- **Se guarda en la tabla `backup_messages`** de `media_catalog.db`, con el
  remitente de cada mensaje (en grupos, cada participante). Reimportar el
  mismo archivo no duplica mensajes. Los backups de grupo importados antes
  de que existiera el remitente quedan a nombre de un solo participante:
  reimpórtalos para corregirlo.
- **Formatos de fecha aceptados:** `23/02/24 21:50 - `, y también con coma
  tras la fecha, año de 4 dígitos, día o mes de un dígito y reloj de 12 horas
  (`23/2/2024, 9:50 p. m. - `). Siempre se lee como día/mes. Si no reconoce
  ningún mensaje, termina con error en vez de importar cero.
- **Lo que suele quedar sin encontrar:** tarjetas de contacto `.vcf`, stickers
  de apps de terceros (con nombres tipo hash) y lo enviado después del último
  escaneo del catálogo.

## Opcional: backup `.zip` de un chat que ya no existe, `organize_zip_backup.py`

Si vaciaste o borraste el chat pero tienes su exportación oficial **con
multimedia** (un `.zip`), el contenido real ya está adentro. Este script lo
organiza sin teléfonos ni catálogo:

```bash
python3 organize_zip_backup.py "Chat de WhatsApp con Ana.zip" --chat-name "Ana" --out export_ana_zip
```

Aplica las mismas reglas que `match_media.py`: un archivo por contenido y
organización por remitente, con `Compartido/`. Genera `chat.txt`,
`chat.json`, `media_resultado.json` y, si el `.txt` menciona archivos que
no vienen en el zip, `media_faltante.json`.

Trata el contenido del zip como no confiable: solo acepta adjuntos que estén
dentro del propio zip, y revisa que haya espacio en disco antes de
extraerlo.

## Solución de problemas

- **`database disk image is malformed`**: la base se copió mientras WhatsApp
  escribía. Vuelve a correr `extract_msgstore.sh`, que detiene la app antes
  de copiar.
- **`adb: more than one device/emulator`**: hay varios teléfonos
  conectados. Antepone `ANDROID_SERIAL=<serial>` al comando.
- **`su: inaccessible or not found`**: ese teléfono no tiene root. Solo el
  teléfono compañero lo necesita.
- **Remitentes que salen como números**: falta `--wa-db`, o la persona no
  está en tus contactos.
- **Muchos archivos en `media_faltante.json`**: construye el catálogo y usa
  `--catalog`. Lo que siga faltando probablemente nunca se descargó en el
  teléfono principal.

## Interfaz web

Todo lo anterior también se puede hacer desde el navegador. Consulta
[web/README.md](web/README.md).
