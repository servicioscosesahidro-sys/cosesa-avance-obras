"""Backups automáticos de la base de datos y las fotos hacia un repositorio
PRIVADO de GitHub aparte, usando la API de contenidos de GitHub (sin
necesitar git instalado). Esto resuelve dos problemas a la vez:

1. Sirve como copia de seguridad externa, por si algo sale mal.
2. Como el hosting gratuito (Render) borra el disco en cada actualización o
   reinicio de la app, al arrancar la app intenta restaurar automáticamente
   el último backup disponible ANTES de crear una base de datos vacía — así
   los datos sobreviven sin pagar un disco persistente.

El backup se dispara solo, unos segundos después de cada cambio en los datos
(se carga un avance, se edita un ítem, se sube una foto, etc.), así que ante
un reinicio se pierde, como mucho, lo de los últimos segundos. Además hay un
backup de seguridad cada 20 minutos aunque no se detecten cambios.

Variables de entorno necesarias:
  GITHUB_BACKUP_TOKEN  -> token de acceso personal con permiso de escritura
                          sobre el repo de backups (scope "repo").
  GITHUB_BACKUP_REPO   -> "usuario/repositorio", ej:
                          "servicioscosesahidro-sys/cosesa-avance-obras-backups"
  GITHUB_BACKUP_BRANCH -> rama a usar (opcional, default "main").

Si no están configuradas, todas las funciones de este módulo no hacen nada
— la app sigue funcionando igual que antes, solo sin backups.
"""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile

import requests
from urllib.parse import quote

from db import DATA_DIR, DB_PATH

GITHUB_API = "https://api.github.com"
BACKUP_PATH_IN_REPO = "backup/latest.zip"
INTERVALO_BACKUP_SEGUNDOS = 12 * 3600  # backup de seguridad aunque no haya cambios (ya se hace uno con cada cambio)
REVISION_SEGUNDOS = 5                 # cada cuánto se mira si hubo cambios
QUIETO_SEGUNDOS = 8                   # se espera a que los cambios "se calmen"
ESPERA_MAXIMA_SEGUNDOS = 60           # tope si hay cambios continuos

_backup_lock = threading.Lock()
# Si el último intento de restaurar falló (y había un backup), NO se sube ningún
# backup nuevo: una base vacía no debe pisar el backup bueno.
_restore_fallo = False


def _config():
    token = os.environ.get("GITHUB_BACKUP_TOKEN")
    repo = os.environ.get("GITHUB_BACKUP_REPO")
    branch = os.environ.get("GITHUB_BACKUP_BRANCH", "main")
    if not (token and repo):
        return None
    return {"token": token, "repo": repo, "branch": branch}


def _headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _snapshot_db(dest_path):
    """Copia consistente de la base de datos (segura aunque otra conexión
    esté escribiendo en ese momento), usando la API de backup de SQLite."""
    src = sqlite3.connect(DB_PATH, timeout=30)
    try:
        dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


# Nuevo esquema (desde el 30/11): la base y los archivos chicos van en
# backup/db.zip (pesa menos de 1 MB, sube en segundos) y cada foto se sube
# aparte en backup/archivos/<ruta>, una sola vez. Antes iba todo en un único
# zip de más de 40 MB que ya no llegaba a subirse.
DB_ZIP_EN_REPO = "backup/db.zip"
ARCHIVOS_EN_REPO = "backup/archivos/"
TOPE_ZIP_BYTES = 5 * 1024 * 1024     # archivos más grandes que esto van sueltos aunque no sean fotos


def _es_archivo_suelto(rel_path, tam):
    rel = rel_path.replace("\\", "/")
    return rel.startswith(("uploads/", "compras_adjuntos/")) or tam > TOPE_ZIP_BYTES


def _archivos_locales():
    """[(ruta_absoluta, ruta_relativa_con_/, tamaño)] de DATA_DIR, sin temporales de SQLite."""
    out = []
    for root, _dirs, files in os.walk(DATA_DIR):
        for name in files:
            if name == ".init.lock" or name.endswith(("-wal", "-shm", "-journal")):
                continue
            full = os.path.join(root, name)
            try:
                tam = os.path.getsize(full)
            except OSError:
                continue
            out.append((full, os.path.relpath(full, DATA_DIR).replace("\\", "/"), tam))
    return out


def _zip_chico(dest_zip):
    """Zip con la base (copia consistente) y los demás archivos chicos que no son fotos."""
    db_abs = os.path.abspath(DB_PATH)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for full, rel, tam in _archivos_locales():
                if os.path.abspath(full) == db_abs:
                    snap = os.path.join(tmp, "snapshot.db")
                    _snapshot_db(snap)
                    zf.write(snap, rel)
                elif not _es_archivo_suelto(rel, tam):
                    try:
                        zf.write(full, rel)
                    except FileNotFoundError:
                        pass


def _blob_sha(path):
    """Hash que usa git para un archivo: sirve para saber si GitHub ya lo tiene igual."""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % os.path.getsize(path))
    with open(path, "rb") as f:
        for pedazo in iter(lambda: f.read(1024 * 1024), b""):
            h.update(pedazo)
    return h.hexdigest()


def _url_contenido(cfg, ruta):
    return f"{GITHUB_API}/repos/{cfg['repo']}/contents/" + quote(ruta)


def _arbol_remoto(cfg, headers):
    """{ruta: sha} de todo lo que hay en el repo de backups."""
    r = requests.get(f"{GITHUB_API}/repos/{cfg['repo']}/git/trees/{quote(cfg['branch'])}",
                     headers=headers, params={"recursive": "1"}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"GitHub respondió {r.status_code} al listar el repo de backups")
    return {e["path"]: e["sha"] for e in r.json().get("tree", []) if e.get("type") == "blob"}


def _subir(cfg, headers, ruta, path_local, sha_remoto, mensaje):
    with open(path_local, "rb") as f:
        contenido = base64.b64encode(f.read()).decode("ascii")
    payload = {"message": mensaje, "content": contenido, "branch": cfg["branch"]}
    if sha_remoto:
        payload["sha"] = sha_remoto
    r = requests.put(_url_contenido(cfg, ruta), headers=headers, json=payload, timeout=120)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub respondió {r.status_code} al subir {ruta}: {r.text[:200]}")


def _log(msg):
    print("[backup] " + msg, flush=True)


ultimo_resultado = {"ok": None, "mensaje": "", "cuando": None}


def estado_backup():
    return dict(ultimo_resultado, en_curso=_backup_lock.locked())


def backup_now():
    """Sube la base (db.zip) y las fotos que falten al repo de backups.
    Devuelve (ok: bool, mensaje: str)."""
    cfg = _config()
    if cfg is None:
        return False, "El backup automático no está configurado (faltan variables de entorno)."
    if not os.path.exists(DB_PATH):
        return False, "Todavía no hay base de datos para respaldar."
    if _restore_fallo:
        return False, "No se sube backup: falló la restauración y no se quiere pisar el backup bueno con una base vacía."
    try:
        _c = sqlite3.connect(DB_PATH, timeout=30)
        try:
            n_obras = _c.execute("SELECT COUNT(*) FROM obras").fetchone()[0]
        finally:
            _c.close()
    except Exception:
        n_obras = 0
    if n_obras == 0:
        return False, "La base no tiene ninguna obra: no se sube backup (para no pisar uno bueno con una base vacía)."

    if not _backup_lock.acquire(blocking=False):
        return False, "Ya hay un backup en curso."
    try:
        ok, mensaje = False, ""
        try:
            headers = _headers(cfg["token"])
            remoto = _arbol_remoto(cfg, headers)
            cuando = time.strftime("%Y-%m-%d %H:%M:%S")
            # 1) La base de datos y los archivos chicos
            with tempfile.TemporaryDirectory() as tmp:
                zp = os.path.join(tmp, "db.zip")
                _zip_chico(zp)
                _subir(cfg, headers, DB_ZIP_EN_REPO, zp, remoto.get(DB_ZIP_EN_REPO), f"backup automático ({cuando})")
                kb = round(os.path.getsize(zp) / 1024)
            # 2) Las fotos y archivos grandes que GitHub todavía no tiene (o cambiaron)
            subidas, mb = 0, 0.0
            for full, rel, tam in _archivos_locales():
                if not _es_archivo_suelto(rel, tam):
                    continue
                ruta = ARCHIVOS_EN_REPO + rel
                try:
                    sha_local = _blob_sha(full)
                except OSError:
                    continue
                if remoto.get(ruta) == sha_local:
                    continue
                _subir(cfg, headers, ruta, full, remoto.get(ruta), f"backup de archivo: {rel}")
                subidas += 1
                mb += tam / 1048576
            ok = True
            mensaje = f"Backup subido correctamente: base de datos ({kb} KB)" + (
                f" y {subidas} foto(s)/archivo(s) nuevos ({mb:.1f} MB)." if subidas else "; las fotos ya estaban respaldadas.")
        except Exception as e:
            mensaje = f"Error al hacer el backup: {e}"
        ultimo_resultado.update(ok=ok, mensaje=mensaje, cuando=time.strftime("%Y-%m-%d %H:%M:%S"))
        _log(mensaje)
        return ok, mensaje
    finally:
        _backup_lock.release()


def backup_en_segundo_plano():
    """Para el botón "Hacer backup ahora": arranca el backup sin hacer esperar a la página."""
    if _backup_lock.locked():
        return False
    threading.Thread(target=backup_now, daemon=True).start()
    return True


def _bajar(cfg, headers, ruta, destino):
    h = dict(headers)
    h["Accept"] = "application/vnd.github.raw+json"
    r = requests.get(_url_contenido(cfg, ruta), headers=h, params={"ref": cfg["branch"]}, timeout=300, stream=True)
    if r.status_code != 200:
        raise RuntimeError(f"GitHub respondió {r.status_code} al bajar {ruta}")
    os.makedirs(os.path.dirname(destino) or ".", exist_ok=True)
    with open(destino, "wb") as f:
        for pedazo in r.iter_content(1024 * 1024):
            f.write(pedazo)


def restore_latest():
    """Si todavía no hay base de datos local, baja el último backup:
    primero el zip viejo completo (si existe, trae las fotos hasta el 25/11),
    después las fotos sueltas y por último la base de datos más nueva (db.zip).
    No hace nada si ya existe una base de datos o si no está configurado."""
    if os.path.exists(DB_PATH) and os.path.getsize(DB_PATH) > 0:
        return False, "Ya había una base de datos local, no se restauró nada."
    cfg = _config()
    if cfg is None:
        return False, "El backup automático no está configurado."
    global _restore_fallo
    try:
        headers = _headers(cfg["token"])
        remoto = _arbol_remoto(cfg, headers)
        if BACKUP_PATH_IN_REPO not in remoto and DB_ZIP_EN_REPO not in remoto:
            return False, "Todavía no hay ningún backup guardado (primera vez)."
        os.makedirs(DATA_DIR, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            for ruta_zip in (BACKUP_PATH_IN_REPO, None, DB_ZIP_EN_REPO):
                if ruta_zip is None:
                    for ruta in remoto:
                        if ruta.startswith(ARCHIVOS_EN_REPO):
                            rel = ruta[len(ARCHIVOS_EN_REPO):]
                            destino = os.path.normpath(os.path.join(DATA_DIR, rel))
                            if destino.startswith(os.path.normpath(DATA_DIR) + os.sep):
                                _bajar(cfg, headers, ruta, destino)
                    continue
                if ruta_zip not in remoto:
                    continue
                zp = os.path.join(tmp, os.path.basename(ruta_zip))
                _bajar(cfg, headers, ruta_zip, zp)
                with zipfile.ZipFile(zp) as zf:
                    zf.extractall(DATA_DIR)
        _log("Backup restaurado correctamente.")
        return True, "Backup restaurado correctamente."
    except Exception as e:
        _restore_fallo = True
        _log(f"Error al restaurar el backup: {e}")
        return False, f"Error al restaurar el backup: {e}"


def _firma_datos():
    """Huella de la carpeta de datos: cambia cada vez que se modifica la base
    de datos o se agrega/borra una foto. Devuelve (mtime_máximo, cantidad)."""
    ultimo = 0.0
    cantidad = 0
    for root, _dirs, files in os.walk(DATA_DIR):
        for name in files:
            if name == ".init.lock":
                continue
            try:
                m = os.path.getmtime(os.path.join(root, name))
            except OSError:
                continue
            cantidad += 1
            if m > ultimo:
                ultimo = m
    return ultimo, cantidad


def iniciar_backup_periodico():
    """Arranca un hilo en segundo plano que vigila la carpeta de datos: apenas
    detecta cambios (y se calman unos segundos) hace un backup. Además hace uno
    cada 12 horas de todas formas. No hace nada si no está configurado."""
    if _config() is None:
        return

    def loop():
        ultima_firma = _firma_datos()   # lo que ya existe al arrancar no se re-sube
        ultimo_backup = time.time()
        cambio_desde = None             # desde cuándo hay cambios pendientes
        ultimo_cambio_visto = None
        proximo_intento = 0             # después de un backup fallido se espera antes de reintentar
        while True:
            time.sleep(REVISION_SEGUNDOS)
            try:
                ahora = time.time()
                firma = _firma_datos()
                if firma != ultima_firma:
                    if cambio_desde is None:
                        cambio_desde = ahora
                    ultimo_cambio_visto = ahora
                    ultima_firma = firma

                hay_pendiente = cambio_desde is not None
                calmado = hay_pendiente and (ahora - ultimo_cambio_visto) >= QUIETO_SEGUNDOS
                demasiado = hay_pendiente and (ahora - cambio_desde) >= ESPERA_MAXIMA_SEGUNDOS
                toca_seguridad = (ahora - ultimo_backup) >= INTERVALO_BACKUP_SEGUNDOS

                if (calmado or demasiado or toca_seguridad) and ahora >= proximo_intento:
                    ok, _msg = backup_now()
                    if _msg == "Ya hay un backup en curso.":
                        continue
                    if ok:
                        ultimo_backup = time.time()
                        cambio_desde = None
                        ultimo_cambio_visto = None
                        # el propio backup no modifica datos, pero por las dudas:
                        ultima_firma = _firma_datos()
                    else:
                        # no pierde lo pendiente, pero espera 5 minutos antes de reintentar
                        # (antes reintentaba cada 5 segundos y saturaba el servidor)
                        if cambio_desde is None:
                            cambio_desde = ahora
                        proximo_intento = time.time() + 300
            except Exception:
                pass

    hilo = threading.Thread(target=loop, daemon=True)
    hilo.start()
