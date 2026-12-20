# Exportador de WhatsApp por rango de fechas

WhatsApp solo deja exportar un chat completo, sin filtrar por fechas. Este
proyecto extrae la base de mensajes de un teléfono Android y te permite sacar
el texto y la multimedia de cualquier chat en el rango que quieras, organizada
por remitente y tipo de archivo.

Funciona por línea de comandos o desde una interfaz web.

> **Uso responsable.** Está pensado para respaldar **tus propias**
> conversaciones desde **tus propios** teléfonos. Maneja mensajes privados sin
> cifrar: no lo uses con cuentas o dispositivos ajenos.

## Cómo funciona

WhatsApp guarda los mensajes en `msgstore.db`, una base SQLite dentro de la
app. En el teléfono principal esa base solo sale cifrada en los backups, pero
en un teléfono **rooteado vinculado como dispositivo compañero**
(multidispositivo) se puede leer sin cifrar y sin cerrar la sesión del
principal.

El compañero casi nunca descarga la multimedia, solo guarda su hash SHA-256.
Por eso los archivos reales se recuperan del **teléfono principal**, que sí
los tiene, verificando cada uno por hash.

```
teléfono compañero (root) ──► msgstore.db ──► texto del chat + índice de multimedia
teléfono principal (sin root) ──────────────► archivos reales, verificados por hash
```

## ¿Qué herramienta uso?

| Situación | Herramienta |
|---|---|
| Exportar un chat que sigue en tus teléfonos | `query_chat.py` y luego `match_media.py` |
| Exportar varios chats o buscar un archivo entre todos | `build_media_catalog.py` (catálogo de todo el teléfono) |
| Al compañero le falta historial viejo | `parse_whatsapp_backup.py` con un backup oficial `.txt` |
| El chat ya no existe en ningún teléfono, pero tienes su `.zip` | `organize_zip_backup.py` |
| Prefieres no usar la terminal | La interfaz web en `android/web/` |

## Requisitos

- Python 3.9 o más reciente (probado con 3.14). Los scripts solo usan la
  biblioteca estándar; la interfaz web necesita además Flask, que se instala
  en el entorno propio del proyecto (ver abajo).
- `adb` (Android Platform Tools).
- Un teléfono Android **con root** (Magisk o similar) vinculado a tu cuenta
  como dispositivo compañero. Es el que aporta `msgstore.db`.
- Tu teléfono principal conectado por USB con depuración activada, para
  recuperar la multimedia. No necesita root.

## Inicio rápido

Primero crea el entorno de Python del proyecto, una sola vez, desde la raíz
del repositorio:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r android/web/requirements.txt
```

Los comandos `python3 ...` de esta documentación suponen que el entorno está
activo. En VS Code se activa solo en cada terminal nueva (lo configura
`.vscode/settings.json`); en otra terminal, actívalo con
`source .venv/bin/activate`.

Por línea de comandos:

```bash
cd android
./extract_msgstore.sh                         # trae msgstore.db y wa.db del compañero
python3 query_chat.py --wa-db wa.db --contact "Ana" \
    --since 2026-01-01 --until 2026-03-31 --out export_ana
python3 match_media.py --media-index export_ana/media_index.json \
    --out export_ana/media                    # baja la multimedia del principal
```

Con varios teléfonos conectados, elige cuál usar con `ANDROID_SERIAL=<serial>`
delante de cada comando (el serial sale de `adb devices`).

Con la interfaz web:

```bash
cd android/web
WEB_USER=usuario WEB_PASSWORD=contraseña python3 app.py
```

Luego abre `http://localhost:8081`.

## Documentación

- [android/README.md](android/README.md): cada script en detalle, qué genera
  y por qué funciona así.
- [android/web/README.md](android/web/README.md): la interfaz web, su
  seguridad y su configuración.

## Estructura

```
android/
├── extract_msgstore.sh         extrae msgstore.db y wa.db del teléfono compañero
├── query_chat.py               texto e índice de multimedia de un chat, por fechas
├── match_media.py              recupera la multimedia del teléfono principal
├── build_media_catalog.py      catálogo SQLite de toda la multimedia
├── parse_whatsapp_backup.py    importa un backup oficial .txt (sin multimedia)
├── organize_zip_backup.py      organiza un backup oficial .zip (con multimedia)
├── media_kind.py, adb_utils.py funciones compartidas
└── web/                        interfaz web (Flask + Bootstrap)
```

## Privacidad

El repositorio no contiene ningún dato: las bases, los backups, las
exportaciones y el estado de la web están en `.gitignore`. Todo lo que generan
las herramientas queda en tu equipo, sin cifrar. Revisa `git status` antes de
cada commit y guarda tus exportaciones en un lugar seguro.

## Nota histórica

Hubo una segunda vía, ya retirada, que leía los mensajes desde WhatsApp Web
(a través de [ZapZap](https://github.com/rugendata/zapzap) y el protocolo
DevTools de Chrome, reutilizando la inyección de
[`whatsapp-web.js`](https://github.com/pedroslopez/whatsapp-web.js)). Las dos
vías coincidieron en la fecha del primer mensaje disponible de un chat de
prueba. Un backup oficial mostró después que el chat empezaba mucho antes:
ambas dependían de lo que había alcanzado a sincronizar el dispositivo
vinculado. Esa vía se retiró porque el catálogo y la importación de backups
oficiales cubren mejor lo que aportaba.
