"""Clasifica un item de multimedia de WhatsApp en una categoría, a partir de
la carpeta real que WhatsApp usa en el dispositivo (message_media.file_path,
p. ej. "Media/WhatsApp Images/...") y, si no hay path, del mime_type — que es
el caso común de los stickers, que WhatsApp casi nunca registra con path.
"""


def classify(mime_type, file_path=None):
    """Devuelve 'imagenes' | 'videos' | 'gifs' | 'stickers' | 'notas_voz'
    | 'audio' | 'documentos'."""
    if file_path:
        low = file_path.lower()
        if "sticker" in low:
            return "stickers"
        if "animated gif" in low or "gifs" in low:
            return "gifs"
        if "voice note" in low:
            return "notas_voz"
        if "audio" in low:
            return "audio"
        if "video" in low:
            return "videos"
        if "image" in low:
            return "imagenes"
        if "document" in low:
            return "documentos"

    mime = (mime_type or "").split(";")[0].strip().lower()
    if mime == "image/webp":
        return "stickers"
    if mime.startswith("image/"):
        return "imagenes"
    if mime.startswith("video/"):
        return "videos"
    if "opus" in mime or mime == "audio/ogg":
        return "notas_voz"
    if mime.startswith("audio/"):
        return "audio"
    return "documentos"


# Categoría a partir de la carpeta de primer nivel bajo Media/ en el
# dispositivo — a diferencia de classify(), que clasifica *mensajes*, esto
# cubre también archivos del teléfono principal que no corresponden a ningún mensaje de
# chat (fotos de perfil, fondos de pantalla, estados, cache).
FOLDER_CATEGORY = {
    "WhatsApp Images": "imagenes",
    "WhatsApp Video": "videos",
    "WhatsApp Animated Gifs": "gifs",
    "WhatsApp Stickers": "stickers",
    "WhatsApp Backup Excluded Stickers": "stickers",
    "WhatsApp Sticker Packs": "stickers",
    "WhatsApp Voice Notes": "notas_voz",
    "WhatsApp Video Notes": "notas_video",
    "WhatsApp Audio": "audio",
    "WhatsApp Documents": "documentos",
    "WhatsApp Profile Photos": "fotos_perfil",
    ".Statuses": "estados",
}


def classify_folder(root_folder):
    """Categoría de un archivo del catálogo del teléfono principal a partir de su
    carpeta de primer nivel bajo Media/ (p. ej. "WhatsApp Images",
    ".Statuses"). Todo lo que no está en FOLDER_CATEGORY (WallPaper,
    WhatsApp AI Media, .Links, Bug Report Attachments, etc.) cae en 'otros'."""
    return FOLDER_CATEGORY.get(root_folder, "otros")
