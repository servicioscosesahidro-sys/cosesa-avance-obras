"""Módulo "Compras" de la Plataforma COSESA.

Solicitudes de compra, órdenes de compra (OC), recepción en depósito con
remitos/facturas y gastos por centro de costos. La pantalla es una sola página
(templates/compras_app.html) que lee y guarda documentos JSON:

- maestros/<tipo>-<n>: proveedores, artículos, centros de costos, depósitos,
  compradores, formas de pago (partidos en bloques de hasta 450).
- solicitudes/<id>: solicitudes de compra.
- ordenes/<OC0000077>: órdenes de compra (el id es el número).

Cada documento tiene una versión: si dos personas guardan el mismo documento
a la vez, el segundo guardado se rechaza (409) y la pantalla recarga lo último,
así nunca se pisan cambios (por ejemplo un remito cargado en depósito mientras
el comprador edita la OC). Cada cambio suma un número de secuencia global, y la
pantalla pide solo lo que cambió desde la última vez.

El número de OC lo reserva el servidor dentro de una transacción, así nunca se
repite. Aprobar solicitudes y OC exige el permiso "comp_aprobar" y la
firma se toma siempre del usuario que inició sesión.

Todo vive en la misma base SQLite, así que entra en los backups a GitHub.
Se registra desde app.py con init_app(app, helpers).
"""
import base64
import json
import os
import re
import smtplib
import ssl
import threading
import uuid
from email.message import EmailMessage

from flask import abort, flash, jsonify, redirect, request, send_file, url_for

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PANEL_HTML = os.path.join(BASE_DIR, "templates", "compras_app.html")

PRIMER_NUMERO_OC = 77
MAIL_COSESA = "info@cosesahidro.com"           # copia de cada OC enviada a un proveedor
EXT_ADJUNTOS = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
TOPE_ADJUNTO = 20 * 1024 * 1024          # la primera OC real es la OC0000077
COLECCIONES = ("maestros", "solicitudes", "ordenes")
# Datos maestros que solo cambia un administrador del módulo (los proveedores y
# artículos los puede agregar cualquier usuario de Compras mientras arma una OC).
MAESTROS_ADMIN = ("centros", "depositos", "compradores", "formasPago", "aprobadores")

SCHEMA = """
CREATE TABLE IF NOT EXISTS compras_docs (
    col TEXT NOT NULL,
    id TEXT NOT NULL,
    data TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    seq INTEGER NOT NULL,
    borrado INTEGER NOT NULL DEFAULT 0,
    actualizado_en TEXT DEFAULT (datetime('now')),
    actualizado_por TEXT,
    PRIMARY KEY (col, id)
);
CREATE INDEX IF NOT EXISTS idx_compras_docs_seq ON compras_docs(seq);
CREATE TABLE IF NOT EXISTS compras_meta (
    clave TEXT PRIMARY KEY,
    valor TEXT
);
"""


def migrate(conn):
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO compras_meta (clave, valor) VALUES ('seq', '0')")
    conn.execute("INSERT OR IGNORE INTO compras_meta (clave, valor) VALUES ('prox_oc', ?)", (str(PRIMER_NUMERO_OC),))


def _oc_num(n):
    return "OC" + str(n).zfill(7)


def init_app(app, h):
    """h: helpers de app.py (get_db, get_current_user, cosesa_required, puede, is_admin)."""
    get_db = h.get_db

    def _err(msg, code=400, **extra):
        return jsonify({"ok": False, "error": msg, **extra}), code

    def _nombre(user):
        return user["nombre"] or user["username"]

    def _usa(user):
        return h.puede("ver_compras", user)

    def _aprueba(user):
        return h.puede("comp_aprobar", user)

    def _admin(user):
        return h.puede("comp_admin", user)

    CLAVES = ("comp_solicitudes", "comp_aprobar", "comp_oc", "comp_anular", "comp_recepcion", "comp_pagos", "comp_maestros", "comp_admin")

    def _permisos(user):
        return [k for k in CLAVES if h.puede(k, user)]

    def _cambios(viejo, nuevo, ignorar=()):
        return {k for k in set(viejo) | set(nuevo)
                if k not in ignorar and json.dumps(viejo.get(k), sort_keys=True) != json.dumps(nuevo.get(k), sort_keys=True)}

    def _sin_vinculos_oc(items):
        return [{k: v for k, v in (it or {}).items() if k != "oc"} for it in (items or [])]

    def _permiso_necesario(col, did, viejo, data):
        """Permisos que hacen falta para este guardado (según qué cambió)."""
        if col == "maestros":
            return {"comp_admin" if did.split("-")[0] in MAESTROS_ADMIN else "comp_maestros"}
        if col == "solicitudes":
            if not viejo:
                return {"comp_solicitudes"}
            necesita = set()
            if json.dumps(viejo.get("decision"), sort_keys=True) != json.dumps(data.get("decision"), sort_keys=True):
                if data.get("decision"):
                    necesita.add("comp_aprobar")
                else:
                    necesita.add("comp_solicitudes")     # volver a "solicitada" es editarla
            elif viejo.get("estado") != data.get("estado"):
                necesita.add("comp_solicitudes")
            resto = _cambios(viejo, data, ignorar=("decision", "log", "ocNumero", "items", "estado"))
            if resto or _sin_vinculos_oc(viejo.get("items")) != _sin_vinculos_oc(data.get("items")):
                necesita.add("comp_solicitudes")
            elif (json.dumps(viejo.get("items")) != json.dumps(data.get("items"))
                  or viejo.get("ocNumero") != data.get("ocNumero")) and not necesita:
                necesita.add("comp_oc")                 # solo se marcaron los artículos con su OC al emitirla
            return necesita or {"ver_compras"}
        # ordenes
        if not viejo:
            return {"comp_oc"}
        necesita = set()
        cambios = _cambios(viejo, data, ignorar=("log", "aprobacion", "_quitarPorEdicion"))
        if "pago" in cambios:
            necesita.add("comp_pagos")
            cambios.discard("pago")
        if "recepciones" in cambios or ("cierre" in cambios and data.get("estado") == "cerrada"):
            necesita.add("comp_recepcion")
            cambios -= {"recepciones", "cierre", "estado"}
        if data.get("estado") == "anulada" and viejo.get("estado") != "anulada":
            necesita.add("comp_anular")
            cambios -= {"estado", "anulacion"}
        if (data.get("reabierta") and not viejo.get("reabierta")) or "cierresAnteriores" in cambios:
            necesita.add("comp_anular")
            cambios -= {"estado", "reabierta", "cierresAnteriores", "cierre"}
        if cambios or data.get("_quitarPorEdicion"):
            necesita.add("comp_oc")
        return necesita or {"ver_compras"}

    def _meta(db, clave, defecto="0"):
        r = db.execute("SELECT valor FROM compras_meta WHERE clave = ?", (clave,)).fetchone()
        return r["valor"] if r else defecto

    def _set_meta(db, clave, valor):
        db.execute("INSERT INTO compras_meta (clave, valor) VALUES (?, ?) "
                   "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor", (clave, str(valor)))

    def _nuevo_seq(db):
        n = int(_meta(db, "seq", "0")) + 1
        _set_meta(db, "seq", n)
        return n

    def _valida(col, did):
        return col in COLECCIONES and isinstance(did, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", did or "")

    # ------------------------------------------------------------------ página
    @app.route("/compras")
    @h.cosesa_required
    def compras_app():
        user = h.get_current_user()
        if not _usa(user):
            flash("No tenés acceso al módulo Compras. Pedíselo a un administrador.", "error")
            return redirect(url_for("plataforma_inicio"))
        resp = send_file(PANEL_HTML, mimetype="text/html", max_age=0)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ------------------------------------------------------------------ datos
    @app.route("/compras/api/datos")
    @h.cosesa_required
    def compras_api_datos():
        """Documentos cambiados desde 'desde' (0 = todos). Incluye los borrados
        para que la pantalla los saque."""
        user = h.get_current_user()
        if not _usa(user):
            return _err("Sin acceso al módulo Compras.", 403)
        try:
            desde = int(request.args.get("desde", "0"))
        except ValueError:
            desde = 0
        db = get_db()
        if desde <= 0:
            rows = db.execute("SELECT col, id, data, version, seq, borrado FROM compras_docs WHERE borrado = 0").fetchall()
        else:
            rows = db.execute("SELECT col, id, data, version, seq, borrado FROM compras_docs WHERE seq > ?", (desde,)).fetchall()
        seq = int(_meta(db, "seq", "0"))
        prox = int(_meta(db, "prox_oc", str(PRIMER_NUMERO_OC)))
        # Usuarios COSESA de la app: de acá se tildan los compradores y quién aprueba
        usuarios = [{"username": u["username"], "nombre": _nombre(u), "aprueba": _aprueba(u)}
                    for u in db.execute("SELECT * FROM usuarios WHERE rol IN ('cosesa','cosesa_admin') ORDER BY nombre")]
        db.close()
        docs = []
        for r in rows:
            d = None
            if not r["borrado"]:
                try:
                    d = json.loads(r["data"])
                except ValueError:
                    continue
            docs.append({"col": r["col"], "id": r["id"], "data": d, "v": r["version"], "borrado": bool(r["borrado"])})
        return jsonify({
            "ok": True, "seq": seq, "completo": desde <= 0, "docs": docs, "prox_oc": prox,
            "usuario": {"nombre": _nombre(user), "username": user["username"],
                        "aprobar": _aprueba(user), "admin": _admin(user), "permisos": _permisos(user)},
            "usuarios": usuarios,
            "urls": {"inicio": url_for("plataforma_inicio"), "logout": url_for("logout")},
        })

    def _aprobador(db, aprobador_id):
        """Persona de la lista "Quién aprueba" (Configuración de Compras), o None."""
        if not aprobador_id:
            return None
        for r in db.execute("SELECT data FROM compras_docs WHERE col = 'maestros' AND id LIKE 'aprobadores-%' AND borrado = 0"):
            try:
                for it in json.loads(r["data"]).get("items") or []:
                    if it.get("id") == aprobador_id:
                        return it
            except ValueError:
                pass
        return None

    def _leer(db, col, did):
        return db.execute("SELECT data, version, borrado FROM compras_docs WHERE col = ? AND id = ?", (col, did)).fetchone()

    @app.route("/compras/api/doc", methods=["POST"])
    @h.cosesa_required
    def compras_api_guardar():
        user = h.get_current_user()
        if not _usa(user):
            return _err("Sin acceso al módulo Compras.", 403)
        body = request.get_json(silent=True) or {}
        col, did, data, v = body.get("col"), body.get("id"), body.get("data"), body.get("v")
        if not _valida(col, did) or not isinstance(data, dict):
            return _err("Datos inválidos.")
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = _leer(db, col, did)
            actual = row["version"] if row and not row["borrado"] else 0
            if v is not None and int(v) != actual:
                db.rollback()
                return _err("Otra persona guardó cambios en este documento recién. Se recargó lo último: revisalo y volvé a intentar.", 409)
            viejo = {}
            if row and not row["borrado"]:
                try:
                    viejo = json.loads(row["data"])
                except ValueError:
                    viejo = {}
            faltan = [k for k in _permiso_necesario(col, did, viejo, data) if not h.puede(k, user)]
            if faltan:
                db.rollback()
                return _err("No tenés permiso para este cambio en Compras. Pedíselo a un administrador.", 403)
            # Firmas: solo con permiso, y siempre con el usuario que inició sesión
            if col == "ordenes":
                if json.dumps(viejo.get("aprobacion"), sort_keys=True) != json.dumps(data.get("aprobacion"), sort_keys=True):
                    if data.get("aprobacion"):
                        if not _aprueba(user):
                            db.rollback()
                            return _err("No tenés permiso para aprobar órdenes de compra.", 403)
                        ap = _aprobador(db, data["aprobacion"].get("aprobadorId"))
                        fecha = str(data["aprobacion"].get("fecha") or "")[:16]
                        if ap:   # aprueba otra persona de la lista; lo registra el usuario logueado
                            data["aprobacion"] = {"aprobadorId": ap["id"], "nombre": ap.get("nombre") or "",
                                                  "iniciales": (ap.get("iniciales") or "").upper(),
                                                  "userId": user["username"], "registradoPor": _nombre(user), "fecha": fecha}
                        else:
                            data["aprobacion"] = {"userId": user["username"], "nombre": _nombre(user), "fecha": fecha}
                    elif viejo.get("aprobacion") and viejo["aprobacion"].get("userId") != user["username"] \
                            and not _aprueba(user) and not data.get("_quitarPorEdicion"):
                        db.rollback()
                        return _err("No tenés permiso para quitar la aprobación.", 403)
                data.pop("_quitarPorEdicion", None)
            if col == "solicitudes":
                if json.dumps(viejo.get("decision"), sort_keys=True) != json.dumps(data.get("decision"), sort_keys=True) \
                        and data.get("decision"):
                    if not _aprueba(user):
                        db.rollback()
                        return _err("No tenés permiso para aprobar o rechazar solicitudes.", 403)
                    ap = _aprobador(db, data["decision"].get("aprobadorId"))
                    if ap:
                        data["decision"].update({"usuario": user["username"], "nombre": ap.get("nombre") or "",
                                                 "iniciales": (ap.get("iniciales") or "").upper(), "registro": _nombre(user)})
                    else:
                        data["decision"].update({"usuario": user["username"], "nombre": _nombre(user), "registro": _nombre(user)})
            seq = _nuevo_seq(db)
            texto = json.dumps(data, ensure_ascii=False)
            if row:
                db.execute("UPDATE compras_docs SET data = ?, version = ?, seq = ?, borrado = 0, "
                           "actualizado_en = datetime('now'), actualizado_por = ? WHERE col = ? AND id = ?",
                           (texto, actual + 1, seq, _nombre(user), col, did))
            else:
                db.execute("INSERT INTO compras_docs (col, id, data, version, seq, actualizado_por) VALUES (?, ?, ?, 1, ?, ?)",
                           (col, did, texto, seq, _nombre(user)))
            db.commit()
            # Aviso por mail a los que aprueban: OC nueva sin aprobar, o que perdió la aprobación al editarla
            if col == "ordenes" and data.get("estado") == "abierta" and not data.get("aprobacion"):
                nueva = not (row and not row["borrado"])
                perdio = bool(viejo.get("aprobacion"))
                if nueva or perdio:
                    _avisar_aprobadores(data, request.host_url, _nombre(user), "nueva" if nueva else "editada")
            return jsonify({"ok": True, "v": actual + 1, "seq": seq, "data": data})
        finally:
            db.close()

    @app.route("/compras/api/borrar", methods=["POST"])
    @h.cosesa_required
    def compras_api_borrar():
        user = h.get_current_user()
        if not _usa(user):
            return _err("Sin acceso al módulo Compras.", 403)
        body = request.get_json(silent=True) or {}
        col, did = body.get("col"), body.get("id")
        if not _valida(col, did):
            return _err("Datos inválidos.")
        if col == "ordenes":
            return _err("Las órdenes de compra no se borran: se anulan.", 403)
        clave = ("comp_admin" if did.split("-")[0] in MAESTROS_ADMIN else "comp_maestros") if col == "maestros" else "comp_solicitudes"
        if not h.puede(clave, user):
            return _err("No tenés permiso para este cambio en Compras. Pedíselo a un administrador.", 403)
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = _leer(db, col, did)
            if row and not row["borrado"] and col == "solicitudes":
                # Una solicitud que ya generó una OC no se borra
                for o in db.execute("SELECT data FROM compras_docs WHERE col = 'ordenes' AND borrado = 0"):
                    oc = json.loads(o["data"] or "{}")
                    usa = oc.get("solicitudId") == did
                    for l in oc.get("items") or []:
                        orig = l.get("origen")
                        for x in (orig if isinstance(orig, list) else [orig] if orig else []):
                            if isinstance(x, dict) and x.get("solId") == did:
                                usa = True
                    if usa:
                        db.rollback()
                        return _err("No se puede eliminar: la solicitud ya generó la " + str(oc.get("numero") or "OC") + ".", 409)
            if row and not row["borrado"]:
                seq = _nuevo_seq(db)
                db.execute("UPDATE compras_docs SET borrado = 1, data = '{}', version = version + 1, seq = ?, "
                           "actualizado_en = datetime('now'), actualizado_por = ? WHERE col = ? AND id = ?",
                           (seq, _nombre(user), col, did))
            db.commit()
            return jsonify({"ok": True})
        finally:
            db.close()

    # ------------------------------------------------------------ numeración
    @app.route("/compras/api/oc-numero", methods=["POST"])
    @h.cosesa_required
    def compras_api_numero():
        """Reserva el próximo número de OC (nunca se repite, aunque dos
        personas emitan a la vez)."""
        user = h.get_current_user()
        if not _usa(user):
            return _err("Sin acceso al módulo Compras.", 403)
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            n = int(_meta(db, "prox_oc", str(PRIMER_NUMERO_OC)))
            while db.execute("SELECT 1 FROM compras_docs WHERE col = 'ordenes' AND id = ?", (_oc_num(n),)).fetchone():
                n += 1
            _set_meta(db, "prox_oc", n + 1)
            db.commit()
            return jsonify({"ok": True, "n": n, "numero": _oc_num(n)})
        finally:
            db.close()

    @app.route("/compras/api/oc-numero/proximo", methods=["POST"])
    @h.cosesa_required
    def compras_api_numero_proximo():
        user = h.get_current_user()
        if not _admin(user):
            return _err("Solo un administrador de Compras puede cambiar la numeración.", 403)
        try:
            n = int((request.get_json(silent=True) or {}).get("prox"))
        except (TypeError, ValueError):
            return _err("Número inválido.")
        if n < 1:
            return _err("Número inválido.")
        db = get_db()
        try:
            if db.execute("SELECT 1 FROM compras_docs WHERE col = 'ordenes' AND id = ?", (_oc_num(n),)).fetchone():
                return _err(_oc_num(n) + " ya existe.")
            _set_meta(db, "prox_oc", n)
            _nuevo_seq(db)
            db.commit()
            return jsonify({"ok": True, "prox_oc": n})
        finally:
            db.close()

    # ------------------------------------------------------------ adjuntos de la OC
    def _dir_adjuntos():
        from db import DATA_DIR
        d = os.path.join(DATA_DIR, "compras_adjuntos")
        os.makedirs(d, exist_ok=True)
        return d

    @app.route("/compras/api/adjuntos", methods=["POST"])
    @h.cosesa_required
    def compras_api_adjuntar():
        """Sube un documento (PDF o imagen) para adjuntar a una OC. Devuelve sus datos;
        la pantalla los agrega a la lista 'adjuntos' de la OC."""
        user = h.get_current_user()
        if not h.puede("comp_oc", user):
            return _err("No tenés permiso para adjuntar documentos a las OC.", 403)
        f = request.files.get("archivo")
        if not f or not f.filename:
            return _err("No llegó ningún archivo.")
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in EXT_ADJUNTOS:
            return _err("Solo se pueden adjuntar PDF, JPG o PNG.")
        datos = f.read()
        if len(datos) > TOPE_ADJUNTO:
            return _err("El archivo pesa más de 20 MB.")
        aid = uuid.uuid4().hex + ext
        with open(os.path.join(_dir_adjuntos(), aid), "wb") as out:
            out.write(datos)
        return jsonify({"ok": True, "adjunto": {"id": aid, "nombre": f.filename[:120], "tipo": EXT_ADJUNTOS[ext],
                                                "tam": len(datos), "por": _nombre(user)}})

    @app.route("/compras/api/adjuntos/<aid>")
    @h.cosesa_required
    def compras_api_adjunto(aid):
        if not _usa(h.get_current_user()):
            abort(403)
        if not re.fullmatch(r"[0-9a-f]{32}\.(pdf|jpg|jpeg|png)", aid or ""):
            abort(404)
        ruta = os.path.join(_dir_adjuntos(), aid)
        if not os.path.isfile(ruta):
            abort(404)
        return send_file(ruta, mimetype=EXT_ADJUNTOS["." + aid.rsplit(".", 1)[1]], max_age=3600)

    # ------------------------------------------ aviso por mail: OC para aprobar
    def _mails_aprobadores(db):
        """Mail de cada persona de 'Quién aprueba'. Si no tiene, se usa el de la misma persona en 'Compradores'."""
        maes = {}
        for r in db.execute("SELECT id, data FROM compras_docs WHERE col = 'maestros' AND borrado = 0 "
                            "AND (id LIKE 'aprobadores-%' OR id LIKE 'compradores-%')"):
            try:
                maes.setdefault(r["id"].split("-")[0], []).extend(json.loads(r["data"]).get("items") or [])
            except ValueError:
                pass
        norm = lambda v: re.sub(r"\s+", " ", str(v or "").strip().lower())
        comp = maes.get("compradores", [])
        out = []
        for a in maes.get("aprobadores", []):
            if a.get("inactivo"):
                continue
            m = (a.get("email") or "").strip()
            if not m:
                c = next((c for c in comp if c.get("email") and ((a.get("usuario") and c.get("usuario") == a.get("usuario"))
                                                                 or norm(c.get("nombre")) == norm(a.get("nombre")))), None)
                m = (c or {}).get("email", "").strip()
            if _mail_valido(m) and m.lower() not in [x.lower() for x in out]:
                out.append(m)
        return out, maes

    def _mandar_mail(cfg, msg):
        if cfg["ssl"] or cfg["port"] == 465:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ssl.create_default_context(), timeout=40) as s_:
                s_.login(cfg["user"], cfg["password"])
                s_.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=40) as s_:
                s_.starttls(context=ssl.create_default_context())
                s_.login(cfg["user"], cfg["password"])
                s_.send_message(msg)

    def _avisar_aprobadores(oc, base_url, quien, motivo):
        cfg = _smtp_config()
        if cfg is None:
            return
        oc = json.loads(json.dumps(oc))

        def tarea():
            db = get_db()
            try:
                para, maes = _mails_aprobadores(db)
                prov_nombre = ""
                for r in db.execute("SELECT data FROM compras_docs WHERE col = 'maestros' AND id LIKE 'proveedores-%' AND borrado = 0"):
                    for it in json.loads(r["data"]).get("items") or []:
                        if it.get("id") == oc.get("proveedorId"):
                            prov_nombre = it.get("razon") or ""
                centros = {}
                for r in db.execute("SELECT data FROM compras_docs WHERE col = 'maestros' AND id LIKE 'centros-%' AND borrado = 0"):
                    for it in json.loads(r["data"]).get("items") or []:
                        centros[it.get("id")] = ((it.get("codigo") + " · ") if it.get("codigo") else "") + (it.get("nombre") or "")
            finally:
                db.close()
            if not para:
                app.logger.warning("Aviso de OC %s: nadie de 'Quién aprueba' tiene mail cargado", oc.get("numero"))
                return
            sub = 0.0
            for l in oc.get("items") or []:
                try:
                    sub += float(l.get("cantidad") or 0) * float(l.get("precio") or 0)
                except (TypeError, ValueError):
                    pass
            try:
                iva = float(oc.get("iva") or 0)
            except (TypeError, ValueError):
                iva = 0.0
            mon = "US$" if oc.get("moneda") == "USD" else "$"
            fmt = lambda n: mon + " " + f"{n:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            numero = oc.get("numero") or oc.get("id")
            link = base_url.rstrip("/") + "/compras?oc=" + str(oc.get("id"))
            lineas = "\n".join(f"  · {l.get('cantidad')} {l.get('unidad') or ''} {l.get('descripcion') or ''}".rstrip()
                               for l in (oc.get("items") or [])[:15])
            if len(oc.get("items") or []) > 15:
                lineas += f"\n  · … y {len(oc['items']) - 15} artículos más"
            msg = EmailMessage()
            msg["Subject"] = (f"OC {numero} para aprobar" if motivo == "nueva" else f"OC {numero} modificada: hay que aprobarla de nuevo") + \
                             (f" · {prov_nombre}" if prov_nombre else "")
            msg["From"] = cfg["from"]
            msg["To"] = ", ".join(para)
            msg.set_content(
                ("Hay una orden de compra nueva esperando tu aprobación." if motivo == "nueva"
                 else "Se modificó una orden de compra que ya estaba aprobada y hay que aprobarla de nuevo.") + "\n\n"
                f"OC: {numero}\nProveedor: {prov_nombre or '—'}\nCentro de costos: {centros.get(oc.get('centroId'), '—')}\n"
                f"Total sin IVA: {fmt(sub)}\nTotal con IVA: {fmt(sub * (1 + iva / 100))}\n"
                f"Cargada por: {quien}\n\nArtículos:\n{lineas}\n\n"
                f"Para verla y aprobarla entrá acá:\n{link}\n\n"
                "— Plataforma COSESA (aviso automático, no respondas este mail)")
            try:
                _mandar_mail(cfg, msg)
            except Exception as e:   # el aviso no debe frenar la carga de la OC
                app.logger.warning("No se pudo mandar el aviso de la OC %s: %s", numero, e)

        threading.Thread(target=tarea, daemon=True).start()

    # ------------------------------------------------------------ enviar la OC por mail
    def _smtp_config():
        host = os.environ.get("SMTP_HOST", "").strip()
        usuario = os.environ.get("SMTP_USER", "").strip()
        clave = os.environ.get("SMTP_PASSWORD", "")
        if not (host and usuario and clave):
            return None
        return {"host": host, "port": int(os.environ.get("SMTP_PORT", "587") or 587), "user": usuario, "password": clave,
                "from": os.environ.get("SMTP_FROM", "").strip() or usuario,
                "ssl": os.environ.get("SMTP_SSL", "").strip().lower() in ("1", "true", "si", "sí")}

    def _mail_valido(m):
        return bool(re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", m or ""))

    @app.route("/compras/api/enviar", methods=["POST"])
    @h.cosesa_required
    def compras_api_enviar():
        """Envía la OC (PDF armado en la pantalla) al mail del proveedor, con copia a
        info@cosesahidro.com. Guarda el mail en la ficha del proveedor y registra el envío en la OC."""
        user = h.get_current_user()
        if not h.puede("comp_oc", user):
            return _err("No tenés permiso para enviar órdenes de compra.", 403)
        body = request.get_json(silent=True) or {}
        oc_id, para = body.get("oc"), (body.get("para") or "").strip()
        if not _mail_valido(para):
            return _err("El mail del proveedor no es válido.")
        try:
            pdf = base64.b64decode(body.get("pdf") or "", validate=True)
        except (ValueError, TypeError):
            return _err("No llegó el PDF de la OC.")
        if not pdf.startswith(b"%PDF"):
            return _err("No llegó el PDF de la OC.")
        cfg = _smtp_config()
        if cfg is None:
            return _err("El envío de mails todavía no está configurado en el servidor (faltan SMTP_HOST, SMTP_USER y SMTP_PASSWORD en Render).", 400, sin_smtp=True)
        db = get_db()
        try:
            row = _leer(db, "ordenes", oc_id) if _valida("ordenes", oc_id) else None
            if not row or row["borrado"]:
                return _err("No se encontró la OC.", 404)
            oc = json.loads(row["data"])
            # Mail del proveedor (se guarda para la próxima)
            prov_nombre = ""
            pid = oc.get("proveedorId")
            for r in db.execute("SELECT id, data, version FROM compras_docs WHERE col = 'maestros' AND id LIKE 'proveedores-%' AND borrado = 0").fetchall():
                d = json.loads(r["data"])
                for it in d.get("items") or []:
                    if it.get("id") == pid:
                        prov_nombre = it.get("razon") or ""
                        if (it.get("email") or "").strip().lower() != para.lower():
                            it["email"] = para
                            db.execute("UPDATE compras_docs SET data = ?, version = version + 1, seq = ?, actualizado_en = datetime('now'), actualizado_por = ? WHERE col = 'maestros' AND id = ?",
                                       (json.dumps(d, ensure_ascii=False), _nuevo_seq(db), _nombre(user), r["id"]))
            numero = oc.get("numero") or oc_id
            msg = EmailMessage()
            msg["Subject"] = f"Orden de compra {numero} - COSESA"
            msg["From"] = cfg["from"]
            msg["To"] = para
            msg["Cc"] = MAIL_COSESA
            msg["Reply-To"] = MAIL_COSESA
            msg.set_content(
                f"Estimados{(' de ' + prov_nombre) if prov_nombre else ''}:\n\n"
                f"Les enviamos adjunta la orden de compra {numero} de COMPAÑÍA DE OBRAS Y SERVICIOS ESPECIALES S.A.\n\n"
                f"Por favor envíen la factura a {MAIL_COSESA} y carguen en la factura y en el remito el número de esta orden de compra.\n\n"
                f"Saludos,\n{_nombre(user)}\nCOSESA")
            msg.add_attachment(pdf, maintype="application", subtype="pdf", filename=f"{numero}.pdf")
            try:
                if cfg["ssl"] or cfg["port"] == 465:
                    with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ssl.create_default_context(), timeout=40) as s_:
                        s_.login(cfg["user"], cfg["password"])
                        s_.send_message(msg)
                else:
                    with smtplib.SMTP(cfg["host"], cfg["port"], timeout=40) as s_:
                        s_.starttls(context=ssl.create_default_context())
                        s_.login(cfg["user"], cfg["password"])
                        s_.send_message(msg)
            except Exception as e:
                db.rollback()
                return _err(f"No se pudo enviar el mail: {e}", 502)
            # Registro del envío en la OC
            oc.setdefault("envios", []).append({"fecha": body.get("fecha") or "", "para": para, "cc": MAIL_COSESA, "por": _nombre(user)})
            oc.setdefault("log", []).append({"fecha": body.get("fecha") or "", "por": _nombre(user), "accion": f"Envió la OC a {para} (copia a {MAIL_COSESA})"})
            db.execute("UPDATE compras_docs SET data = ?, version = version + 1, seq = ?, actualizado_en = datetime('now'), actualizado_por = ? WHERE col = 'ordenes' AND id = ?",
                       (json.dumps(oc, ensure_ascii=False), _nuevo_seq(db), _nombre(user), oc_id))
            db.commit()
            return jsonify({"ok": True})
        finally:
            db.close()

    # ------------------------------------------- solicitudes desde Mantenimiento
    # Desde el stock de repuestos de Mantenimiento se piden los que están bajo el mínimo.
    # La solicitud queda en Compras como cualquier otra (estado "solicitada").
    def _maestro(db, tipo):
        out = []
        for r in db.execute("SELECT data FROM compras_docs WHERE col = 'maestros' AND id LIKE ? AND borrado = 0 ORDER BY id",
                            (tipo + "-%",)):
            try:
                out += json.loads(r["data"]).get("items") or []
            except ValueError:
                pass
        return out

    def _norm(v):
        import unicodedata
        v = unicodedata.normalize("NFD", str(v or "").lower())
        return re.sub(r"\s+", " ", "".join(c for c in v if unicodedata.category(c) != "Mn")).strip()

    def _solicitudes(db):
        out = []
        for r in db.execute("SELECT data FROM compras_docs WHERE col = 'solicitudes' AND borrado = 0"):
            try:
                out.append(json.loads(r["data"]))
            except ValueError:
                pass
        return out

    def _pedidos_pendientes(db):
        """partId de Mantenimiento -> solicitudes abiertas que lo piden (sin recibir todavía)."""
        ocs = {}
        for r in db.execute("SELECT id, data FROM compras_docs WHERE col = 'ordenes' AND borrado = 0"):
            try:
                ocs[r["id"]] = json.loads(r["data"])
            except ValueError:
                pass
        res = {}
        for s in _solicitudes(db):
            if s.get("estado") not in ("solicitada", "aprobada"):
                continue
            for it in s.get("items") or []:
                pid = it.get("partId")
                if not pid:
                    continue
                oc = ocs.get((it.get("oc") or {}).get("id")) if it.get("oc") else None
                if oc and oc.get("estado") == "cerrada":
                    continue
                res.setdefault(pid, []).append({"numero": s.get("numero"), "estado": s.get("estado"),
                                                "cantidad": it.get("cantidad"), "oc": (oc or {}).get("numero") if oc and oc.get("estado") != "anulada" else None})
        return res

    @app.route("/mantenimiento/api/compras/opciones")
    @h.cosesa_required
    def compras_desde_mant_opciones():
        user = h.get_current_user()
        if not h.puede("mant_compras", user):
            return _err("No tenés permiso para pedir compras desde Mantenimiento.", 403)
        db = get_db()
        try:
            inactivo = lambda c: _norm(c.get("activo")) in ("no", "false", "0", "inactivo", "n")
            centros = [{"id": c.get("id"), "nombre": ((c.get("codigo") + " · ") if c.get("codigo") else "") + (c.get("nombre") or "")}
                       for c in _maestro(db, "centros") if c.get("id") and not inactivo(c)]
            depositos = [{"id": d.get("id"), "centroId": d.get("centroId") or "",
                          "nombre": ((d.get("codigo") + " · ") if d.get("codigo") else "") + (d.get("nombre") or "")}
                         for d in _maestro(db, "depositos") if d.get("id") and not d.get("cerrado") and not d.get("unificadoEn")]
            return jsonify({"ok": True, "centros": centros, "depositos": depositos, "pendientes": _pedidos_pendientes(db),
                            "verCompras": h.puede("ver_compras", user), "solicitante": _nombre(user)})
        finally:
            db.close()

    @app.route("/mantenimiento/api/compras/solicitud", methods=["POST"])
    @h.cosesa_required
    def compras_desde_mant_crear():
        user = h.get_current_user()
        if not h.puede("mant_compras", user):
            return _err("No tenés permiso para pedir compras desde Mantenimiento.", 403)
        body = request.get_json(silent=True) or {}
        lineas = body.get("items") or []
        if not isinstance(lineas, list) or not lineas or len(lineas) > 200:
            return _err("Elegí al menos un repuesto.")
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            articulos = _maestro(db, "articulos")
            por_cod = {_norm(a.get("codigo")): a for a in articulos if a.get("codigo")}
            por_desc = {_norm(a.get("descripcion")): a for a in articulos if a.get("descripcion")}
            items = []
            for i, l in enumerate(lineas):
                try:
                    cant = float(l.get("cantidad"))
                except (TypeError, ValueError):
                    cant = 0
                nombre = str(l.get("nombre") or "").strip()[:200]
                if cant <= 0 or not nombre:
                    db.rollback()
                    return _err("Revisá las cantidades: todas tienen que ser mayores a cero.")
                vacio = lambda v: "" if str(v or "").strip() in ("—", "–", "-", "s/c", "S/C") else str(v or "").strip()
                codigo = vacio(l.get("codigo"))[:80]
                marca = vacio(l.get("marca"))[:80]
                desc = nombre + (" " + marca if marca and _norm(marca) not in _norm(nombre) else "")
                desc_cod = desc + (" (" + codigo + ")" if codigo else "")
                a = (por_cod.get(_norm(codigo)) if codigo else None) or por_desc.get(_norm(desc)) or por_desc.get(_norm(nombre))
                stock_txt = "Stock %s · mín. %s · máx. %s" % (l.get("stock"), l.get("min"), l.get("max"))
                usado = ", ".join(str(x) for x in (l.get("usadoEn") or [])[:6])
                items.append({
                    "lid": "l%d%s" % (i, uuid.uuid4().hex[:5]), "origen": None,
                    "articuloId": a.get("id") if a else None,
                    "codigo": (a.get("codigo") if a else codigo) or "",
                    "descripcion": (a.get("descripcion") if a else desc_cod),
                    "cantidad": int(cant) if cant == int(cant) else cant,
                    "unidad": (a.get("unidad") if a else "") or "un",
                    "obs": stock_txt + (" · Usado en " + usado if usado else ""),
                    "partId": str(l.get("partId") or "")[:60],
                })
            sols = _solicitudes(db)
            n = max([int(re.sub(r"\D", "", str(s.get("numero") or "")) or 0) for s in sols] + [0]) + 1
            from datetime import datetime
            try:
                from zoneinfo import ZoneInfo
                ahora = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))
            except Exception:
                ahora = datetime.now()
            prio = body.get("prioridad") if body.get("prioridad") in ("Normal", "Urgente", "Baja") else "Normal"
            did = "s" + uuid.uuid4().hex[:14]
            obs = str(body.get("obs") or "").strip()[:2000]
            doc = {
                "id": did, "numero": "SC-%04d" % n, "estado": "solicitada",
                "creada": ahora.strftime("%Y-%m-%d %H:%M"), "creadaPor": _nombre(user),
                "solicitante": _nombre(user), "fecha": ahora.strftime("%Y-%m-%d"),
                "necesita": str(body.get("necesita") or "")[:10], "prioridad": prio,
                "centroId": str(body.get("centroId") or "")[:80], "depositoId": str(body.get("depositoId") or "")[:80],
                "proveedorId": "", "items": items, "origen": "mantenimiento",
                "obs": ("Pedido desde Mantenimiento: repuestos bajo el stock mínimo." + ("\n" + obs if obs else "")),
                "log": [{"fecha": ahora.strftime("%Y-%m-%d %H:%M"), "por": _nombre(user),
                         "accion": "Creó la solicitud desde el stock de Mantenimiento"}],
            }
            seq = _nuevo_seq(db)
            db.execute("INSERT INTO compras_docs (col, id, data, version, seq, actualizado_por) VALUES ('solicitudes', ?, ?, 1, ?, ?)",
                       (did, json.dumps(doc, ensure_ascii=False), seq, _nombre(user)))
            db.commit()
            return jsonify({"ok": True, "numero": doc["numero"], "id": did, "pendientes": _pedidos_pendientes(db)})
        finally:
            db.close()
