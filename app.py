import os
import time

# Hora de Argentina (UTC-3, sin horario de verano). El servidor de Render corre
# en UTC; sin esto todas las horas "ahora" salían 3 horas adelantadas.
os.environ["TZ"] = "ART3"
time.tzset()

import sqlite3
import tempfile
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash, g,
    send_from_directory, abort, send_file, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from db import get_db, init_db, DB_PATH
from backup import restore_latest, backup_now, iniciar_backup_periodico, backup_en_segundo_plano, estado_backup
from charts import gantt_svg, curve_svg, carga_diaria_planificada_svg, carga_diaria_real_svg
from charts import _parse as _parse_fecha_grafico
from charts import TURNOS_OBRA, norm_turnos, segmentos_turno, intervalos_pausas, horas_en_turno, horas_dia_noche
from excel_io import generar_plantilla_cronograma, generar_plantilla_reales, leer_cronograma, leer_reales, norm_clave

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Si se define DATA_DIR (por ejemplo, apuntando a un disco persistente en el
# hosting), las fotos y certificados subidos se guardan ahí en vez de en la
# carpeta del proyecto, igual que la base de datos (ver db.py).
_DATA_DIR = os.environ.get("DATA_DIR")
UPLOAD_DIR = os.path.join(_DATA_DIR, "uploads") if _DATA_DIR else os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_EXT = {"png", "jpg", "jpeg", "webp", "gif"}
ALLOWED_CERT_EXT = {"pdf", "png", "jpg", "jpeg", "webp"}

CHECKLIST_ESTADOS = ("pendiente", "ok", "na")
CHECKLIST_PUNTOS_DEFAULT = ("Lavado", "Secado")
PIEZAS_SUGERIDAS = ("Tapa", "Tapa olla", "Distribuidor", "Aros de flotante", "Cabezal flotante")
CARGOS_PERSONAL = (
    ("supervisores", "Supervisor"),
    ("tecnicos_hs", "Técnico de Higiene y Seguridad"),
    ("punteros", "Puntero"),
    ("operarios", "Operario"),
)
TURNOS = (("dia", "Turno día"), ("noche", "Turno noche"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "cosesa-dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB por request (varias fotos de una vez)

DT_FORMATS = ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d")


def now_local_str():
    """Fecha y hora actuales en el formato que usan los inputs datetime-local."""
    return datetime.now().strftime("%Y-%m-%dT%H:%M")


@app.template_filter("fmtdt")
def fmtdt(value):
    """Muestra una fecha/hora guardada (datetime-local) en formato dd/mm/aaaa hh:mm."""
    if not value:
        return "—"
    for fmt in DT_FORMATS:
        try:
            dt = datetime.strptime(value, fmt)
            if fmt == "%Y-%m-%d":
                return dt.strftime("%d/%m/%Y")
            return dt.strftime("%d/%m/%Y %H:%M")
        except ValueError:
            continue
    return value


def _parse_dt(value):
    if not value:
        return None
    for fmt in DT_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def fmt_duracion(total_minutos):
    """Da formato legible (ej: '1 d 3 h 20 min') a una duración en minutos."""
    if not total_minutos or total_minutos <= 0:
        return "0 min"
    total_minutos = round(total_minutos)
    dias, resto = divmod(total_minutos, 1440)
    horas, minutos = divmod(resto, 60)
    partes = []
    if dias:
        partes.append(f"{dias} d")
    if horas:
        partes.append(f"{horas} h")
    if minutos or not partes:
        partes.append(f"{minutos} min")
    return " ".join(partes)


def demora_minutos(demora):
    """Minutos que duró la demora. Si todavía está abierta (pausa en curso,
    fecha_fin es NULL), cuenta desde que empezó hasta ahora mismo, así las
    horas de trabajo dejan de sumar mientras el ítem sigue pausado."""
    ini = _parse_dt(demora["fecha_inicio"])
    fin = _parse_dt(demora["fecha_fin"]) if demora["fecha_fin"] else datetime.now()
    if not (ini and fin) or fin <= ini:
        return 0
    return (fin - ini).total_seconds() / 60


@app.template_filter("fmtdur")
def fmtdur_filter(demora):
    return fmt_duracion(demora_minutos(demora))


def get_personal(db, item_id):
    """Devuelve {'dia': fila, 'noche': fila} de personal_lavado, creando las filas
    en 0 si todavía no existen para este ítem."""
    rows = db.execute("SELECT * FROM personal_lavado WHERE item_id = ?", (item_id,)).fetchall()
    by_turno = {r["turno"]: r for r in rows}
    faltantes = [turno for turno, _ in TURNOS if turno not in by_turno]
    if faltantes:
        for turno in faltantes:
            db.execute("INSERT INTO personal_lavado (item_id, turno) VALUES (?, ?)", (item_id, turno))
        db.commit()
        rows = db.execute("SELECT * FROM personal_lavado WHERE item_id = ?", (item_id,)).fetchall()
        by_turno = {r["turno"]: r for r in rows}
    return by_turno


def crear_personal_default(db, item_id):
    """Cuadrilla estándar con la que arranca todo ítem nuevo, en AMBOS turnos
    (día y noche): 1 supervisor, 1 técnico de higiene y seguridad, 1 puntero,
    2 operarios y 1 bomba. Se puede modificar a mano después en la ficha."""
    for turno, _ in TURNOS:
        db.execute(
            "INSERT INTO personal_lavado (item_id, turno, supervisores, tecnicos_hs, punteros, operarios, bombas) "
            "VALUES (?, ?, 1, 1, 1, 2, 1)",
            (item_id, turno),
        )


def total_personal(personal_by_turno):
    total_personas = 0
    total_bombas = 0
    for turno, _ in TURNOS:
        row = personal_by_turno.get(turno)
        if row:
            total_personas += row["supervisores"] + row["tecnicos_hs"] + row["punteros"] + row["operarios"]
            total_bombas += row["bombas"]
    return total_personas, total_bombas


def _horas_por_turno(ini, fin, demoras, turnos="ambos", pausas=None):
    """Horas de trabajo netas (descontando demoras) repartidas según el turno en
    que realmente ocurrieron: día 07:00-19:00, noche 19:00-07:00.
    Si la obra trabaja en un solo turno, las horas del otro turno no cuentan
    como trabajo (ni como demora): se informan aparte en "fuera"."""
    turnos = norm_turnos(turnos)
    res = {"dia": 0.0, "noche": 0.0, "fuera": 0.0, "pausa": 0.0}
    if not ini or not fin or fin <= ini:
        return res
    # Pausas planificadas (cambio de frente, etc.): no son trabajo ni demora.
    pausas_int = []
    for pa, pb in intervalos_pausas(pausas):
        pa, pb = max(pa, ini), min(pb, fin)
        if pb > pa:
            pausas_int.append((pa, pb))
            res["pausa"] += horas_en_turno(pa, pb, turnos)
    if turnos != "ambos":
        hd, hn = horas_dia_noche(ini, fin)
        res["fuera"] = hn if turnos == "dia" else hd
    dem = []
    for d in demoras:
        di = _parse_dt(d["fecha_inicio"])
        df = _parse_dt(d["fecha_fin"]) if d["fecha_fin"] else datetime.now()
        if not di or not df:
            continue
        di, df = max(di, ini), min(df, fin)
        if df > di:
            dem.append((di, df))
    dem.extend(pausas_int)
    dem.sort()
    merged = []
    for a, b in dem:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    trabajo, cur = [], ini
    for a, b in merged:
        if a > cur:
            trabajo.append((cur, a))
        cur = max(cur, b)
    if cur < fin:
        trabajo.append((cur, fin))
    for a, b in trabajo:
        hd, hn = horas_dia_noche(a, b)   # cuenta los días completos de una (rápido aunque el rango sea largo)
        if turnos in ("ambos", "dia"):
            res["dia"] += hd
        if turnos in ("ambos", "noche"):
            res["noche"] += hn
    return res


def compute_horas_item(item, demoras, turnos="ambos", pausas=None):
    """Horas totales transcurridas (inicio real -> fin real, o -> ahora si sigue en
    curso), horas de demoras, y horas de trabajo netas (totales menos demoras),
    con el reparto de las horas de trabajo entre turno día y turno noche."""
    inicio = _parse_dt(item["fecha_inicio"])
    if item["estado"] == "finalizado" and item["fecha_fin"]:
        fin = _parse_dt(item["fecha_fin"]) or datetime.now()
    else:
        fin = datetime.now()
    if not inicio or fin < inicio:
        horas_totales = 0.0
    else:
        horas_totales = (fin - inicio).total_seconds() / 3600
    por_turno = _horas_por_turno(inicio, fin, demoras, turnos, pausas)
    horas_trabajo = por_turno["dia"] + por_turno["noche"]
    horas_fuera = por_turno["fuera"]
    horas_pausas = por_turno["pausa"]
    horas_demoras = max(0.0, horas_totales - horas_trabajo - horas_fuera - horas_pausas)
    return {
        "horas_totales": round(horas_totales, 2),
        "horas_demoras": round(horas_demoras, 2),
        "horas_fuera_turno": round(horas_fuera, 2),
        "horas_pausas_plan": round(horas_pausas, 2),
        "turnos": norm_turnos(turnos),
        "horas_trabajo": round(horas_trabajo, 2),
        "horas_dia": por_turno["dia"],
        "horas_noche": por_turno["noche"],
    }


def get_pausas_plan(db, item_id):
    try:
        return db.execute("SELECT * FROM pausas_plan WHERE item_id = ? ORDER BY fecha_inicio", (item_id,)).fetchall()
    except sqlite3.OperationalError:
        return []


def turnos_de_obra(db, obra_id):
    try:
        r = db.execute("SELECT turnos FROM obras WHERE id = ?", (obra_id,)).fetchone()
    except sqlite3.OperationalError:
        return "ambos"
    return norm_turnos(r["turnos"] if r else None)


def recompute_item_horas(db, item_id, persistir=True):
    """Recalcula horas de trabajo netas y las horas-hombre / horas-máquina y las
    guarda en el ítem. Las horas se cuentan SOLO con el personal y las bombas
    del turno en que se trabajó (día 07-19 / noche 19-07)."""
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        return None
    demoras = db.execute("SELECT * FROM demoras WHERE item_id = ?", (item_id,)).fetchall()
    personal = get_personal(db, item_id)
    horas = compute_horas_item(item, demoras, turnos_de_obra(db, item["obra_id"]), get_pausas_plan(db, item_id))
    total_personas, total_bombas = total_personal(personal)
    horas_hombre = horas_maquina = 0.0
    detalle = []
    for turno, nombre in TURNOS:
        h = horas["horas_dia" if turno == "dia" else "horas_noche"]
        row = personal.get(turno)
        personas = (row["supervisores"] + row["tecnicos_hs"] + row["punteros"] + row["operarios"]) if row else 0
        bombas = row["bombas"] if row else 0
        horas_hombre += h * personas
        horas_maquina += h * bombas
        if h > 0:
            detalle.append({"nombre": nombre, "horas": round(h, 2), "personas": personas, "bombas": bombas})
    horas_hombre = round(horas_hombre, 2)
    horas_maquina = round(horas_maquina, 2)
    if persistir:
        # Solo cuando algo cambió de verdad (alta de avance, personal, demora, etc.).
        # Al solo MIRAR una pantalla no se escribe en la base: si no, cada visita
        # modificaba el archivo y disparaba un backup completo a GitHub.
        db.execute(
            "UPDATE items SET horas_hombre = ?, horas_maquina = ? WHERE id = ?",
            (horas_hombre, horas_maquina, item_id),
        )
        db.commit()
    horas["horas_hombre"] = horas_hombre
    horas["horas_maquina"] = horas_maquina
    horas["total_personas"] = total_personas
    horas["total_bombas"] = total_bombas
    horas["detalle_turnos"] = detalle
    return horas


def items_obra_con_horas(db, obra_id):
    """Ítems de la obra con horas hombre/máquina calculadas al momento, sin
    escribir nada en la base (solo lectura)."""
    out = []
    for r in db.execute("SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)).fetchall():
        h = recompute_item_horas(db, r["id"], persistir=False)
        d = dict(r)
        if h:
            d["horas_hombre"] = h["horas_hombre"]
            d["horas_maquina"] = h["horas_maquina"]
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_pdf_token(user_id):
    """Token de corta duración para que Chromium headless pueda ver páginas protegidas al generar un PDF."""
    s = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="pdf-token")
    return s.dumps(user_id)


def _verify_pdf_token(token):
    s = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="pdf-token")
    try:
        return s.loads(token, max_age=120)
    except (BadSignature, SignatureExpired):
        return None


def get_current_user():
    if not hasattr(g, "_user"):
        user_id = session.get("user_id")
        if user_id is None:
            token = request.args.get("pdf_token")
            if token:
                user_id = _verify_pdf_token(token)
        if user_id is None:
            g._user = None
        else:
            db = get_db()
            g._user = db.execute(
                "SELECT * FROM usuarios WHERE id = ?", (user_id,)
            ).fetchone()
            db.close()
    return g._user


@app.context_processor
def inject_user():
    return {"current_user": get_current_user()}


def login_required(role=None):
    """role puede ser un string ('cosesa_admin') o una tupla/lista de roles permitidos
    (('cosesa', 'cosesa_admin')). Si no se pasa, solo exige estar logueado."""
    if role is not None and isinstance(role, str):
        allowed_roles = (role,)
    elif role is not None:
        allowed_roles = tuple(role)
    else:
        allowed_roles = None

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if user is None:
                # Después de iniciar sesión vuelve a la página pedida (ej. el link del mail de una OC)
                if request.method == "GET" and not request.path.startswith(("/static", "/login")) and "/api/" not in request.path:
                    return redirect(url_for("login", next=request.full_path.rstrip("?")))
                return redirect(url_for("login"))
            # Contraseña provisoria puesta por el administrador: primero hay que cambiarla
            if _debe_cambiar_clave(user) and request.endpoint not in ("mi_clave", "logout") \
                    and request.method == "GET" and "/api/" not in request.path:
                return redirect(url_for("mi_clave"))
            if allowed_roles and user["rol"] not in allowed_roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def _debe_cambiar_clave(user):
    try:
        return bool(user["cambiar_clave"])
    except (IndexError, KeyError):
        return False


# Roles de "lado COSESA" (operador y administrador) que pueden ver/cargar información.
COSESA_ROLES = ("cosesa", "cosesa_admin")
# Solo el administrador puede crear/borrar obras, ítems, clientes y usuarios.
admin_required = login_required("cosesa_admin")
cosesa_required = login_required(COSESA_ROLES)


def is_admin(user):
    return user is not None and user["rol"] == "cosesa_admin"


# ---------------------------------------------------------------------------
# Secciones de información (qué ve el cliente / qué lleva el reporte cliente)
# ---------------------------------------------------------------------------

# (clave, etiqueta, grupo, activa por defecto)
SECCIONES = [
    ("cronograma", "Cronograma de la obra (gráfico de barras)", "Obra", True),
    ("curva", "Curva de avance planificado vs. real", "Obra", True),
    ("carga", "Carga diaria planificada y real", "Obra", True),
    ("certificados", "Certificados de obra firmados", "Obra", True),
    ("demoras", "Demoras (detalle y total de horas perdidas)", "Obra", False),
    ("horas", "Horas hombre y horas bomba por tarea", "Obra", False),
    ("aprendizajes", "Aprendizajes de la obra", "Obra", False),
    ("bitacora", "Bitácora de la obra", "Obra", False),
    ("mantenimiento", "Mantenimiento de planta", "Obra", False),
    ("items", "Listado y detalle de ítems / equipos", "Ítems / equipos", True),
    ("item_observaciones", "Observaciones de cada ítem", "Ítems / equipos", True),
    ("item_checklist", "Checklist, piezas y documentos firmados", "Ítems / equipos", True),
    ("item_subtareas", "Subtareas certificadas por etapas", "Ítems / equipos", True),
    ("item_antes_despues", "Fotos de antes y después", "Ítems / equipos", True),
    ("item_progreso", "Fotos de avance durante el trabajo", "Ítems / equipos", True),
    ("item_avances", "Seguimiento día a día (avances con comentarios)", "Ítems / equipos", True),
]
SECCIONES_KEYS = [k for k, _l, _g, _d in SECCIONES]
SECCIONES_DEFAULT = {k for k, _l, _g, d in SECCIONES if d}


def parse_secciones(valor):
    """valor: texto guardado en usuarios.secciones. None => predeterminado."""
    if valor is None:
        return set(SECCIONES_DEFAULT)
    return {x for x in valor.split(",") if x in SECCIONES_KEYS}


def secciones_a_texto(claves):
    return ",".join(k for k in SECCIONES_KEYS if k in set(claves))


def secciones_usuario(user):
    if user is None or user["rol"] in COSESA_ROLES:
        return set(SECCIONES_KEYS)
    try:
        return parse_secciones(user["secciones"])
    except (KeyError, IndexError):
        return set(SECCIONES_DEFAULT)


def secciones_agrupadas():
    grupos = {}
    for k, l, g, d in SECCIONES:
        grupos.setdefault(g, []).append((k, l))
    return grupos


def datos_extra_obra(db, obra_id, p):
    """Datos de las secciones demoras / horas / aprendizajes / bitácora /
    mantenimiento, solo de las que están en el conjunto p."""
    ex = {}
    if "horas" in p:
        items = items_obra_con_horas(db, obra_id)
        tareas = []
        tot = {"hh": 0.0, "hm": 0.0, "trabajo": 0.0, "dia": 0.0, "noche": 0.0}
        for it in items:
            h = recompute_item_horas(db, it["id"], persistir=False) or {}
            tareas.append({
                "nombre": it["nombre"], "tag": it["tag_equipo"], "estado": it["estado"].replace("_", " "),
                "inicio": it["fecha_inicio"], "fin": it["fecha_fin"],
                "trabajo": h.get("horas_trabajo", 0), "dia": round(h.get("horas_dia", 0), 2),
                "noche": round(h.get("horas_noche", 0), 2),
                "hh": h.get("horas_hombre", 0), "hm": h.get("horas_maquina", 0),
            })
            tot["hh"] += h.get("horas_hombre", 0)
            tot["hm"] += h.get("horas_maquina", 0)
            tot["trabajo"] += h.get("horas_trabajo", 0)
            tot["dia"] += h.get("horas_dia", 0)
            tot["noche"] += h.get("horas_noche", 0)
        ex["tareas"] = tareas
        ex["tot"] = {k: round(v, 2) for k, v in tot.items()}
    if "demoras" in p:
        filas = db.execute(
            "SELECT d.*, i.nombre AS item_nombre, i.tag_equipo AS item_tag FROM demoras d "
            "JOIN items i ON i.id = d.item_id WHERE i.obra_id = ? ORDER BY d.fecha_inicio, d.id",
            (obra_id,),
        ).fetchall()
        demoras, dem_min = [], 0
        for d in filas:
            minutos = demora_minutos(d)
            dem_min += minutos
            demoras.append({
                "item": d["item_nombre"], "tag": d["item_tag"], "inicio": d["fecha_inicio"],
                "fin": d["fecha_fin"], "motivo": d["motivo"], "dur": fmt_duracion(minutos),
                "horas": round(minutos / 60, 2), "abierta": not d["fecha_fin"],
            })
        ex["demoras"] = demoras
        ex["total_dem_horas"] = round(dem_min / 60, 2)
        ex["total_dem_dur"] = fmt_duracion(dem_min)
    if "aprendizajes" in p:
        ex["aprendizajes"] = get_aprendizajes(db, obra_id)
    if "bitacora" in p:
        ex["bitacora"] = get_bitacora(db, obra_id)
    if "mantenimiento" in p:
        ex["mantenimientos"] = get_mantenimientos(db, obra_id)
    return ex


@app.context_processor
def inject_secciones():
    return {"SECCIONES_GRUPOS": secciones_agrupadas(), "SECCIONES_DEFAULT": SECCIONES_DEFAULT}



def get_obras_asignadas_ids(db, usuario_id):
    """IDs de las obras que un usuario tipo 'cliente' puede ver."""
    rows = db.execute(
        "SELECT obra_id FROM usuario_obras WHERE usuario_id = ?", (usuario_id,)
    ).fetchall()
    return {r["obra_id"] for r in rows}


def set_obras_asignadas(db, usuario_id, obra_ids):
    """Reemplaza por completo el conjunto de obras visibles para un usuario cliente."""
    db.execute("DELETE FROM usuario_obras WHERE usuario_id = ?", (usuario_id,))
    for obra_id in obra_ids:
        db.execute(
            "INSERT OR IGNORE INTO usuario_obras (usuario_id, obra_id) VALUES (?, ?)",
            (usuario_id, obra_id),
        )


def usuario_puede_ver_obra(db, usuario, obra_id):
    if usuario["rol"] in COSESA_ROLES:
        return ve_todas_las_obras(usuario) or obra_id in get_obras_asignadas_ids(db, usuario["id"])
    return db.execute(
        "SELECT 1 FROM usuario_obras WHERE usuario_id = ? AND obra_id = ?",
        (usuario["id"], obra_id),
    ).fetchone() is not None


@app.context_processor
def inject_is_admin():
    return {"is_admin": is_admin}


# ---------------------------------------------------------------------------
# Usuarios COSESA: obras visibles y permisos por acción
# ---------------------------------------------------------------------------
# El Administrador puede todo y ve todas las obras. El Operador ve "todas las
# obras" o solo las asignadas (usuarios.obras_todas + usuario_obras) y solo
# puede hacer las acciones tildadas en usuarios.permisos (NULL = por defecto,
# que equivale a lo que podía hacer un operador antes de este cambio).

# (clave, etiqueta, grupo, activo por defecto para un operador)
# Permisos de los operadores COSESA, por módulo. En cada módulo el usuario puede
# no tener acceso, solo ver, o editar; si edita, se tilda qué puede editar.
# (clave, etiqueta, por defecto para un operador nuevo)
MODULOS_PERMISOS = [
    {"id": "avance", "nombre": "Avance de obras", "ver": "ver_avance", "ver_def": True,
     "ver_label": "Ver obras, tareas, cronogramas, fotos y registros, y generar reportes y PDF",
     "grupos": [
         ("Obras", [
             ("crear_obras", "Crear obras nuevas", False),
             ("editar_obra", "Editar datos de la obra (turnos, fechas, datos generales) y finalizarla", False),
             ("eliminar_obra", "Eliminar obras", False),
             ("certificados", "Subir certificados de obra", True),
             ("eliminar_certificados", "Eliminar certificados de obra", False),
         ]),
         ("Tareas", [
             ("crear_tareas", "Crear tareas e importar cronograma (Excel)", False),
             ("editar_tareas", "Editar tareas, cronograma planificado, pausas planificadas, fechas reales y orden", True),
             ("eliminar_tareas", "Eliminar tareas", False),
             ("avance", "Registrar avance, pausar, reanudar y finalizar tareas", True),
             ("cancelar_tareas", "Cancelar y reabrir tareas", True),
             ("demoras", "Cargar, editar y eliminar demoras", True),
             ("personal", "Personal asignado y observaciones de la tarea", True),
             ("importar_reales", "Importar tiempos reales y demoras (Excel)", True),
             ("fotos", "Subir y eliminar fotos", True),
             ("checklist", "Checklist, piezas, subtareas y documentos firmados", True),
         ]),
         ("Registros de obra", [
             ("bitacora", "Cargar, editar y eliminar entradas de bitácora", True),
             ("aprendizajes", "Cargar, editar y eliminar aprendizajes", True),
             ("mantenimiento", "Cargar, editar y eliminar mantenimientos de la obra", True),
         ]),
     ]},
    {"id": "preparacion", "nombre": "Preparación de obra", "ver": "ver_preparacion", "ver_def": True,
     "ver_label": "Ver la preparación de las obras (fases, checklist, recursos y equipos)",
     "grupos": [
         ("Tareas de la checklist", [
             ("prep_tareas_estado", "Tildar las tareas: SI / NO / N/A (incluido «marcar todo»)", True),
             ("prep_tareas_responsable", "Cambiar las personas asignadas a las tareas", True),
             ("prep_tareas_agregar", "Agregar tareas", True),
             ("prep_tareas_editar", "Editar tareas: nombre, observaciones y eliminarlas", True),
         ]),
         ("Obra y equipos", [
             ("prep_editar", "Editar datos de la obra (nombre, cliente, fecha, responsable), personal y equipos asignados", True),
             ("prep_equipos", "Editar el catálogo de equipos (agregar, modificar, quitar)", True),
             ("prep_obras", "Sumar obras a preparación, crearlas desde acá y quitarlas", True),
             ("prep_ejecutar", "Pasar obras a ejecución y vincularlas con obras de Avance", False),
         ]),
     ]},
    {"id": "mantenimiento", "nombre": "Mantenimiento", "ver": "ver_mantenimiento", "ver_def": True,
     "ver_label": "Ver equipos, planes, órdenes, solicitudes, stock e indicadores",
     "grupos": [
         ("Órdenes y solicitudes", [
             ("mant_ordenes", "Generar y editar órdenes de mantenimiento (estados, horarios, repuestos usados, copiar)", True),
             ("mant_solicitudes", "Atender solicitudes (marcar resuelta / no requiere orden)", True),
             ("mant_tareas_taller", "Crear tareas en Tareas de taller desde una orden", True),
             ("mant_anular", "Anular órdenes de mantenimiento", False),
         ]),
         ("Equipos y planes", [
             ("mant_equipos", "Agregar y editar equipos / vehículos (y vincularlos con Tareas de taller)", False),
             ("mant_planes", "Crear y editar planes de mantenimiento y planes predeterminados", False),
             ("mant_horas", "Cargar e importar horas / km (Easytrack, lecturas de medidor)", False),
         ]),
         ("Repuestos", [
             ("mant_stock", "Mover stock de repuestos (ingresos por remito y ajustes)", False),
             ("mant_repuestos", "Editar el catálogo de repuestos y consumibles", False),
             ("mant_compras", "Generar solicitudes de compra de repuestos bajo el stock mínimo", False),
         ]),
         ("Configuración", [
             ("mant_alertas", "Configurar alertas por mail", False),
         ]),
     ]},
    {"id": "compras", "nombre": "Compras", "ver": "ver_compras", "ver_def": False,
     "ver_label": "Ver solicitudes, órdenes de compra, recepciones y gastos por centro de costos, y descargar PDF",
     "grupos": [
         ("Solicitudes y órdenes de compra", [
             ("comp_solicitudes", "Crear y editar solicitudes de compra", False),
             ("comp_aprobar", "Aprobar o rechazar solicitudes y aprobar (firmar) órdenes de compra", False),
             ("comp_oc", "Crear, editar y emitir órdenes de compra", False),
             ("comp_anular", "Anular y reabrir órdenes de compra", False),
         ]),
         ("Depósito", [
             ("comp_recepcion", "Cargar remitos y facturas y cerrar órdenes de compra", False),
         ]),
         ("Pagos", [
             ("comp_pagos", "Marcar órdenes de compra como pagadas o impagas", False),
         ]),
         ("Datos", [
             ("comp_maestros", "Agregar, editar e importar proveedores y artículos", False),
             ("comp_admin", "Centros de costos, depósitos, compradores, formas de pago y numeración de OC", False),
         ]),
     ]},
]
MODULO_DE_PERMISO = {}
PERMISOS = []
for _m in MODULOS_PERMISOS:
    PERMISOS.append((_m["ver"], _m["ver_label"], _m["nombre"], _m["ver_def"]))
    MODULO_DE_PERMISO[_m["ver"]] = _m["id"]
    for _g, _lista in _m["grupos"]:
        for _k, _l, _d in _lista:
            PERMISOS.append((_k, _l, _m["nombre"], _d))
            MODULO_DE_PERMISO[_k] = _m["id"]
PERMISOS_KEYS = [k for k, _l, _g, _d in PERMISOS]
PERMISOS_DEFAULT = {k for k, _l, _g, d in PERMISOS if d}
VER_DE_MODULO = {m["id"]: m["ver"] for m in MODULOS_PERMISOS}
# Permisos que vienen solos con "ver" (no se tildan aparte)
IMPLICITOS_DE_VER = {"ver_avance": {"reportes"}}
# Formato viejo (antes del 01/12/2026) -> permisos nuevos
_LEGADO = {
    "preparacion": {"ver_preparacion", "prep_editar", "prep_equipos", "prep_obras", "prep_tareas_estado",
                    "prep_tareas_responsable", "prep_tareas_agregar", "prep_tareas_editar"},
    "modulo_mantenimiento": {"ver_mantenimiento", "mant_ordenes", "mant_solicitudes", "mant_tareas_taller"},
    "modulo_mantenimiento_admin": {"ver_mantenimiento", "mant_ordenes", "mant_solicitudes", "mant_tareas_taller",
                                   "mant_anular", "mant_equipos", "mant_planes", "mant_horas", "mant_stock",
                                   "mant_repuestos", "mant_alertas"},
    "modulo_compras": {"ver_compras", "comp_solicitudes", "comp_oc", "comp_anular", "comp_recepcion", "comp_maestros"},
    "modulo_compras_aprobar": {"ver_compras", "comp_aprobar"},
    "modulo_compras_admin": {"ver_compras", "comp_admin"},
}
_MARCA_V2 = "v2"   # formato del 01/12 a la mañana: "prep_editar" incluía las tareas de la checklist
_MARCA_V3 = "v3"
_TAREAS_PREP = {"prep_tareas_estado", "prep_tareas_responsable", "prep_tareas_agregar", "prep_tareas_editar"}

# Qué permiso exige cada pantalla / acción (por nombre de función de Flask).
ENDPOINT_PERMISO = {
    "crear_obra": "crear_obras",
    "editar_obra": "editar_obra", "finalizar_obra": "editar_obra",
    "eliminar_obra": "eliminar_obra",
    "subir_certificado": "certificados",
    "eliminar_certificado": "eliminar_certificados",
    "crear_item": "crear_tareas", "importar_cronograma_excel": "crear_tareas",
    "eliminar_item": "eliminar_tareas",
    "editar_item": "editar_tareas", "actualizar_plan_item": "editar_tareas",
    "actualizar_fechas_reales": "editar_tareas", "guardar_orden_items": "editar_tareas",
    "registrar_avance": "avance", "pausar_item": "avance", "reanudar_item": "avance",
    "finalizar_item": "avance",
    "cancelar_item": "cancelar_tareas", "reabrir_item": "cancelar_tareas",
    "agregar_demora": "demoras", "cerrar_demora": "demoras", "editar_demora": "demoras",
    "eliminar_demora": "demoras",
    "agregar_pausa_plan": "editar_tareas", "editar_pausa_plan": "editar_tareas", "eliminar_pausa_plan": "editar_tareas",
    "cerrar_pausa_plan": "editar_tareas",
    "actualizar_personal": "personal", "actualizar_observaciones": "personal",
    "importar_reales_excel": "importar_reales",
    "subir_foto": "fotos", "eliminar_foto": "fotos",
    "actualizar_checklist": "checklist", "crear_punto_checklist": "checklist",
    "editar_punto_checklist": "checklist", "eliminar_punto_checklist": "checklist",
    "subir_foto_checklist": "checklist", "crear_pieza": "checklist", "editar_pieza": "checklist",
    "eliminar_pieza": "checklist", "crear_subtarea": "checklist", "editar_subtarea": "checklist",
    "eliminar_subtarea": "checklist", "crear_punto_subtarea": "checklist",
    "editar_punto_subtarea": "checklist", "eliminar_punto_subtarea": "checklist",
    "nueva_bitacora": "bitacora", "editar_bitacora": "bitacora", "eliminar_bitacora": "bitacora",
    "nuevo_aprendizaje": "aprendizajes", "editar_aprendizaje": "aprendizajes",
    "eliminar_aprendizaje": "aprendizajes",
    "nuevo_mantenimiento": "mantenimiento", "editar_mantenimiento": "mantenimiento",
    "mantenimiento_realizado": "mantenimiento", "eliminar_mantenimiento": "mantenimiento",
    "reporte_cliente_opciones": "reportes", "reporte_obra": "reportes", "reporte_obra_pdf": "reportes",
    "certificacion_resumen_html": "reportes", "certificacion_obra_pdf": "reportes",
    "reporte_demoras_obra": "reportes", "reporte_demoras_obra_pdf": "reportes",
    "reporte_interno_obra": "reportes", "reporte_interno_obra_pdf": "reportes",
    "reporte_mantenimiento": "reportes", "reporte_mantenimiento_pdf": "reportes",
    "reporte_aprendizajes": "reportes", "reporte_aprendizajes_pdf": "reportes",
    "checklist_item_html": "reportes", "checklist_item_pdf": "reportes",
    # Preparación de obra (preparacion.py)
    "preparacion_panel": "ver_preparacion", "preparacion_api_estado": "ver_preparacion",
    "preparacion_guardar_obra": "ver_preparacion", "preparacion_crear_obra": "prep_obras",
    "preparacion_quitar_obra": "prep_obras", "preparacion_guardar_equipos": "prep_equipos",
    "preparacion_pasar_a_ejecucion": "prep_ejecutar", "preparacion_vincular_obra": "prep_ejecutar",
    # Módulo Mantenimiento (mantenimiento_app.py)
    "mantenimiento_app": "ver_mantenimiento", "mantenimiento_api_estado": "ver_mantenimiento",
    "mantenimiento_api_guardar": "ver_mantenimiento", "mantenimiento_api_solicitudes": "ver_mantenimiento",
    "mantenimiento_api_solicitud_estado": "ver_mantenimiento",
    "mantenimiento_easytrack_leer": "mant_horas", "mantenimiento_easytrack_estado": "ver_mantenimiento",
    "mantenimiento_easytrack_sincronizar": "mant_horas",
    "compras_desde_mant_opciones": "mant_compras", "compras_desde_mant_crear": "mant_compras",
    # Módulo Compras (compras_app.py)
    "compras_app": "ver_compras", "compras_api_datos": "ver_compras", "compras_api_guardar": "ver_compras",
    "compras_api_borrar": "ver_compras", "compras_api_numero": "comp_oc",
    "compras_api_numero_proximo": "comp_admin", "compras_api_adjuntar": "comp_oc", "compras_api_adjunto": "ver_compras",
    "compras_api_enviar": "comp_oc",
}

# Cómo encontrar la obra a partir del parámetro de la URL.
_OBRA_DE_PARAM = {
    "item_id": "SELECT obra_id FROM items WHERE id = ?",
    "sub_id": "SELECT i.obra_id FROM subtareas s JOIN items i ON i.id = s.item_id WHERE s.id = ?",
    "demora_id": "SELECT i.obra_id FROM demoras d JOIN items i ON i.id = d.item_id WHERE d.id = ?",
    "pieza_id": "SELECT i.obra_id FROM piezas_lavado p JOIN items i ON i.id = p.item_id WHERE p.id = ?",
    "foto_id": "SELECT i.obra_id FROM fotos f JOIN items i ON i.id = f.item_id WHERE f.id = ?",
    "cert_id": "SELECT obra_id FROM certificados WHERE id = ?",
    "ap_id": "SELECT obra_id FROM aprendizajes WHERE id = ?",
    "entrada_id": "SELECT obra_id FROM bitacora WHERE id = ?",
    "mid": "SELECT obra_id FROM mantenimientos WHERE id = ?",
}
_SQL_PUNTO_SUBTAREA = (
    "SELECT i.obra_id FROM subtarea_puntos p JOIN subtareas s ON s.id = p.subtarea_id "
    "JOIN items i ON i.id = s.item_id WHERE p.id = ?"
)
_SQL_PUNTO_CHECKLIST = "SELECT i.obra_id FROM checklist_puntos p JOIN items i ON i.id = p.item_id WHERE p.id = ?"


def _col(user, nombre):
    try:
        return user[nombre]
    except (KeyError, IndexError):
        return None


def parse_permisos(valor):
    """Conjunto de permisos guardados de un operador. Entiende el formato viejo
    (sin módulos): lo que tenía antes lo sigue teniendo."""
    if valor is None:
        res = set(PERMISOS_DEFAULT)
    else:
        partes = {x for x in valor.split(",") if x}
        if _MARCA_V3 in partes:
            res = {x for x in partes if x in PERMISOS_KEYS}
        elif _MARCA_V2 in partes:
            res = {x for x in partes if x in PERMISOS_KEYS}
            if "prep_editar" in res:
                res |= _TAREAS_PREP
        else:
            res = {"ver_avance"} | {x for x in partes if x in PERMISOS_KEYS}
            if "editar_obra" in partes and "preparacion" in partes:
                res.add("prep_ejecutar")
            for viejo, nuevos in _LEGADO.items():
                if viejo in partes:
                    res |= nuevos
    # Sin acceso al módulo no hay permisos de edición de ese módulo
    return {k for k in res if k in VER_DE_MODULO.values() or VER_DE_MODULO[MODULO_DE_PERMISO[k]] in res}


def permisos_a_texto(claves):
    claves = set(claves)
    return ",".join([_MARCA_V3] + [k for k in PERMISOS_KEYS if k in claves])


def permisos_usuario(user):
    if user is None or user["rol"] not in COSESA_ROLES:
        return set()
    if user["rol"] == "cosesa_admin":
        res = set(PERMISOS_KEYS)
    else:
        res = parse_permisos(_col(user, "permisos"))
    for ver, extra in IMPLICITOS_DE_VER.items():
        if ver in res:
            res |= extra
    return res


def puede(clave, user=None):
    user = user if user is not None else get_current_user()
    return clave in permisos_usuario(user)


def ve_todas_las_obras(user):
    if user is None or user["rol"] == "cliente":
        return False
    if user["rol"] == "cosesa_admin":
        return True
    return _col(user, "obras_todas") != 0


def obras_visibles_ids(db, user):
    """None = todas. Si no, el conjunto de IDs de obra que el usuario puede ver."""
    if ve_todas_las_obras(user):
        return None
    return get_obras_asignadas_ids(db, user["id"])


def _sql_filtro_obras(db, user, columna="o.id"):
    """Fragmento SQL ' AND o.id IN (...)' para filtrar listados. '' si ve todas."""
    ids = obras_visibles_ids(db, user)
    if ids is None:
        return ""
    if not ids:
        return " AND 0"
    return f" AND {columna} IN ({','.join(str(int(i)) for i in ids)})"


def _obra_de_request(db):
    args = request.view_args or {}
    if "obra_id" in args:
        return args["obra_id"]
    if "punto_id" in args:
        sql = _SQL_PUNTO_SUBTAREA if request.endpoint.endswith("_punto_subtarea") else _SQL_PUNTO_CHECKLIST
        row = db.execute(sql, (args["punto_id"],)).fetchone()
        return row[0] if row else None
    for param, sql in _OBRA_DE_PARAM.items():
        if param in args:
            row = db.execute(sql, (args[param],)).fetchone()
            return row[0] if row else None
    return None


def _sin_permiso(mensaje):
    if request.is_json:
        return jsonify({"ok": False, "error": mensaje}), 403
    flash(mensaje, "error")
    destino = request.referrer
    if not destino or destino == request.url:
        destino = url_for("cosesa_dashboard")
    return redirect(destino)


# Pantallas de app.py que no son del módulo Avance de obras
_FUERA_DE_AVANCE = {"index", "login", "logout", "static", "uploaded_file", "plataforma_inicio",
                    "backup_ahora_route", "restaurar_backup"}


@app.before_request
def controlar_permisos_operador():
    """Chequeo central para operadores COSESA: obra asignada + permiso de la acción."""
    if request.endpoint in (None, "static", "login", "logout", "uploaded_file"):
        return None
    user = get_current_user()
    if user is None or user["rol"] != "cosesa":
        return None
    mios = permisos_usuario(user)
    if (request.endpoint not in _FUERA_DE_AVANCE and "ver_avance" not in mios
            and getattr(app.view_functions.get(request.endpoint), "__module__", "") == "app"):
        if request.is_json or request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "No tenés acceso al módulo Avance de obras."}), 403
        flash("No tenés acceso al módulo Avance de obras. Pedíselo a un administrador.", "error")
        return redirect(url_for("plataforma_inicio"))
    clave = ENDPOINT_PERMISO.get(request.endpoint)
    if clave and clave not in mios:
        etiqueta = next((l for k, l, _g, _d in PERMISOS if k == clave), clave)
        return _sin_permiso(f"No tenés permiso para esta acción ({etiqueta}). Pedíselo a un administrador.")
    if not ve_todas_las_obras(user):
        db = get_db()
        obra_id = _obra_de_request(db)
        permitido = obra_id is None or obra_id in get_obras_asignadas_ids(db, user["id"])
        db.close()
        if not permitido:
            abort(403)
    return None


def _regex_de_regla(rule):
    import re as _re
    patron = _re.sub(r"<(?:int:)?[^>]+>", "__PARAM__", rule.rule)
    patron = _re.escape(patron).replace("__PARAM__", "[^/]+")
    return "^" + patron + "$"


@app.context_processor
def inject_permisos():
    user = get_current_user()
    bloqueadas = []
    if user is not None and user["rol"] == "cosesa":
        mios = permisos_usuario(user)
        for rule in app.url_map.iter_rules():
            clave = ENDPOINT_PERMISO.get(rule.endpoint)
            if clave and clave not in mios:
                bloqueadas.append(_regex_de_regla(rule))
    return {
        "puede": puede, "PERMISOS": PERMISOS, "PERMISOS_DEFAULT": PERMISOS_DEFAULT,
        "MODULOS_PERMISOS": MODULOS_PERMISOS, "resumen_permisos": resumen_permisos,
        "ICONOS_MODULOS": _iconos_modulos(),
        "PERMISOS_GRUPOS": _permisos_agrupados(), "rutas_bloqueadas": bloqueadas,
    }


def _iconos_modulos():
    import plataforma
    return plataforma._I


def resumen_permisos(user):
    """[(módulo, "Editar"/"Solo ver")] para el listado de usuarios."""
    mios = permisos_usuario(user)
    out = []
    for m in MODULOS_PERMISOS:
        if m["ver"] not in mios:
            continue
        edita = [k for _g, lista in m["grupos"] for k, _l, _d in lista if k in mios]
        total = sum(len(lista) for _g, lista in m["grupos"])
        out.append((m["nombre"], "Solo ver" if not edita else ("Editar" if len(edita) == total else f"Editar ({len(edita)}/{total})")))
    return out


def _permisos_agrupados():
    grupos = {}
    for k, l, g, _d in PERMISOS:
        grupos.setdefault(g, []).append((k, l))
    return grupos


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXT


def allowed_cert_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_CERT_EXT


def save_photo(item_id, file_storage, tipo, comentario, usuario_id, permitir_pdf=False):
    if not file_storage or file_storage.filename == "":
        return None
    if permitir_pdf:
        ok = allowed_cert_file(file_storage.filename)
    else:
        ok = allowed_file(file_storage.filename)
    if not ok:
        flash("Formato no permitido. Subí un PDF o una imagen (jpg, png, webp)." if permitir_pdf
              else "Formato de imagen no permitido.", "error")
        return None
    item_dir = os.path.join(UPLOAD_DIR, str(item_id))
    os.makedirs(item_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
    filename = secure_filename(f"{tipo}_{ts}_{file_storage.filename}")
    file_storage.save(os.path.join(item_dir, filename))
    rel_path = f"{item_id}/{filename}"
    db = get_db()
    db.execute(
        "INSERT INTO fotos (item_id, tipo, filename, comentario, usuario_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (item_id, tipo, rel_path, comentario, usuario_id),
    )
    db.commit()
    db.close()
    return rel_path


def save_certificado(obra_id, file_storage, usuario_id):
    if not file_storage or file_storage.filename == "":
        return None
    if not allowed_cert_file(file_storage.filename):
        flash("Formato no permitido. Subí un PDF o una imagen (jpg, png, webp).", "error")
        return None
    cert_dir = os.path.join(UPLOAD_DIR, "certificados", str(obra_id))
    os.makedirs(cert_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
    filename = secure_filename(f"{ts}_{file_storage.filename}")
    file_storage.save(os.path.join(cert_dir, filename))
    rel_path = f"certificados/{obra_id}/{filename}"
    db = get_db()
    db.execute(
        "INSERT INTO certificados (obra_id, nombre_original, filename, usuario_id) VALUES (?, ?, ?, ?)",
        (obra_id, file_storage.filename, rel_path, usuario_id),
    )
    db.commit()
    db.close()
    return rel_path


def get_or_create_checklist(db, item_id):
    row = db.execute("SELECT * FROM checklist_lavado WHERE item_id = ?", (item_id,)).fetchone()
    if row is None:
        numero = f"COSESA-CL-{item_id:05d}"
        db.execute(
            "INSERT INTO checklist_lavado (item_id, numero_reporte) VALUES (?, ?)",
            (item_id, numero),
        )
        for orden, etiqueta in enumerate(CHECKLIST_PUNTOS_DEFAULT, start=1):
            db.execute(
                "INSERT INTO checklist_puntos (item_id, orden, etiqueta) VALUES (?, ?, ?)",
                (item_id, orden, etiqueta),
            )
        db.commit()
        row = db.execute("SELECT * FROM checklist_lavado WHERE item_id = ?", (item_id,)).fetchone()
    return row


def get_subtareas(db, item_id):
    """Subtareas del ítem; cada una con su checklist propio en la clave 'puntos'."""
    res = []
    for s in db.execute("SELECT * FROM subtareas WHERE item_id = ? ORDER BY orden, id", (item_id,)).fetchall():
        d = dict(s)
        d["puntos"] = db.execute(
            "SELECT * FROM subtarea_puntos WHERE subtarea_id = ? ORDER BY orden, id", (s["id"],)
        ).fetchall()
        res.append(d)
    return res


@app.route("/cosesa/subtareas/<int:sub_id>/puntos/nuevo", methods=["POST"])
@cosesa_required
def crear_punto_subtarea(sub_id):
    db = get_db()
    sub = db.execute("SELECT * FROM subtareas WHERE id = ?", (sub_id,)).fetchone()
    if sub is None:
        db.close()
        abort(404)
    etiqueta = request.form.get("etiqueta", "").strip()
    if etiqueta:
        orden = db.execute(
            "SELECT COALESCE(MAX(orden), 0) + 1 FROM subtarea_puntos WHERE subtarea_id = ?", (sub_id,)
        ).fetchone()[0]
        db.execute(
            "INSERT INTO subtarea_puntos (subtarea_id, etiqueta, orden) VALUES (?,?,?)", (sub_id, etiqueta, orden)
        )
        db.commit()
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=sub["item_id"]) + f"#sub-{sub_id}")


@app.route("/cosesa/subtareas/puntos/<int:punto_id>/editar", methods=["POST"])
@cosesa_required
def editar_punto_subtarea(punto_id):
    db = get_db()
    p = db.execute(
        "SELECT p.*, s.item_id FROM subtarea_puntos p JOIN subtareas s ON s.id = p.subtarea_id WHERE p.id = ?",
        (punto_id,),
    ).fetchone()
    if p is None:
        db.close()
        abort(404)
    etiqueta = request.form.get("etiqueta", "").strip() or p["etiqueta"]
    estado = request.form.get("estado", "pendiente")
    estado = estado if estado in CHECKLIST_ESTADOS else "pendiente"
    db.execute("UPDATE subtarea_puntos SET etiqueta = ?, estado = ? WHERE id = ?", (etiqueta, estado, punto_id))
    db.commit()
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=p["item_id"]) + f"#sub-{p['subtarea_id']}")


@app.route("/cosesa/subtareas/puntos/<int:punto_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_punto_subtarea(punto_id):
    db = get_db()
    p = db.execute(
        "SELECT p.*, s.item_id FROM subtarea_puntos p JOIN subtareas s ON s.id = p.subtarea_id WHERE p.id = ?",
        (punto_id,),
    ).fetchone()
    if p is None:
        db.close()
        abort(404)
    db.execute("DELETE FROM subtarea_puntos WHERE id = ?", (punto_id,))
    db.commit()
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=p["item_id"]) + f"#sub-{p['subtarea_id']}")


@app.route("/cosesa/items/<int:item_id>/subtareas/nueva", methods=["POST"])
@cosesa_required
def crear_subtarea(item_id):
    db = get_db()
    if db.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
        db.close()
        abort(404)
    texto = request.form.get("texto", "").strip()
    if not texto:
        flash("Escribí la descripción de la subtarea.", "error")
    else:
        orden = db.execute(
            "SELECT COALESCE(MAX(orden), 0) + 1 FROM subtareas WHERE item_id = ?", (item_id,)
        ).fetchone()[0]
        db.execute(
            "INSERT INTO subtareas (item_id, texto, orden, fecha) VALUES (?,?,?,?)",
            (item_id, texto, orden, now_local_str()),
        )
        db.commit()
        flash("Subtarea agregada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id) + "#subtareas")


@app.route("/cosesa/subtareas/<int:sub_id>/editar", methods=["POST"])
@cosesa_required
def editar_subtarea(sub_id):
    db = get_db()
    sub = db.execute("SELECT * FROM subtareas WHERE id = ?", (sub_id,)).fetchone()
    if sub is None:
        db.close()
        abort(404)
    texto = request.form.get("texto", "").strip()
    if texto:
        fecha = request.form.get("fecha", "").strip() or sub["fecha"]
        db.execute("UPDATE subtareas SET texto = ?, fecha = ? WHERE id = ?", (texto, fecha, sub_id))
        db.commit()
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=sub["item_id"]) + "#subtareas")


@app.route("/cosesa/subtareas/<int:sub_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_subtarea(sub_id):
    db = get_db()
    sub = db.execute("SELECT * FROM subtareas WHERE id = ?", (sub_id,)).fetchone()
    if sub is None:
        db.close()
        abort(404)
    db.execute("DELETE FROM subtarea_puntos WHERE subtarea_id = ?", (sub_id,))
    db.execute("DELETE FROM subtareas WHERE id = ?", (sub_id,))
    db.commit()
    db.close()
    flash("Subtarea eliminada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=sub["item_id"]) + "#subtareas")


def get_checklist_puntos(db, item_id):
    return db.execute(
        "SELECT * FROM checklist_puntos WHERE item_id = ? ORDER BY orden, id", (item_id,)
    ).fetchall()


def _item_cancelada(it):
    try:
        return bool(it["cancelada"])
    except (KeyError, IndexError):
        return False


def item_excluido(it):
    """True si la tarea no cuenta para el avance total de la obra: está
    cancelada, o fue finalizada a mano con menos del 100% de avance."""
    return _item_cancelada(it) or (it["estado"] == "finalizado" and (it["avance_pct"] or 0) < 100)


def fecha_corte_obra(db, items):
    """Si la obra está finalizada (o todas sus tareas ya terminaron), devuelve
    la fecha/hora en que terminó el último trabajo (fin real de tareas, último
    registro de avance o fin de demora). Los gráficos se cortan ahí en vez de
    llegar hasta hoy. Devuelve None si la obra sigue en curso."""
    if not items:
        return None
    obra = db.execute("SELECT estado FROM obras WHERE id = ?", (items[0]["obra_id"],)).fetchone()
    if obra is None:
        return None

    def _terminada(it):
        return _item_cancelada(it) or it["estado"] == "finalizado" or (it["avance_pct"] or 0) >= 100

    if obra["estado"] != "finalizada" and not all(_terminada(it) for it in items):
        return None
    fechas = []
    for it in items:
        for campo in ("fecha_inicio", "fecha_fin"):
            d = _parse_fecha_grafico(it[campo])
            if d:
                fechas.append(d)
    ids = [it["id"] for it in items]
    marcas = ",".join("?" * len(ids))
    # El último registro de avance solo cuenta si ninguna tarea tiene fechas reales:
    # el avance a veces se carga días después de terminar el trabajo.
    consultas = [f"SELECT MAX(fecha_fin) FROM demoras WHERE item_id IN ({marcas})"]
    if not fechas:
        consultas.append(f"SELECT MAX(fecha) FROM avance_log WHERE item_id IN ({marcas})")
    for sql in consultas:
        d = _parse_fecha_grafico(db.execute(sql, ids).fetchone()[0])
        if d:
            fechas.append(d)
    return max(fechas) if fechas else None


def build_obra_charts(db, items, interactive=False):
    """Devuelve (gantt_html, curve_html) para una lista de ítems de una obra.
    interactive=True agrega al Gantt un link al ítem y botones −/+ de avance
    rápido (solo tiene sentido en la ficha de la obra para COSESA, no en
    reportes/PDFs de solo lectura)."""
    items_con_avances = []
    items_con_demoras = []
    items_con_bombas = []
    corte = fecha_corte_obra(db, items)
    for it in items:
        avances = db.execute(
            "SELECT * FROM avance_log WHERE item_id = ? ORDER BY fecha", (it["id"],)
        ).fetchall()
        # Las tareas canceladas, o finalizadas con avance parcial, no cuentan
        # para el avance total de la obra (curva) ni para la carga diaria.
        if not item_excluido(it):
            items_con_avances.append({"item": it, "avances": avances,
                                      "pausas_int": intervalos_pausas(get_pausas_plan(db, it["id"]))})
        demoras = db.execute(
            "SELECT * FROM demoras WHERE item_id = ? ORDER BY fecha_inicio", (it["id"],)
        ).fetchall()
        pausas = get_pausas_plan(db, it["id"])
        items_con_demoras.append({"item": it, "demoras": demoras, "pausas": pausas})
        personal = get_personal(db, it["id"])
        _, total_bombas = total_personal(personal)
        if not _item_cancelada(it):
            items_con_bombas.append({"item": it, "bombas": total_bombas})
    turnos = turnos_de_obra(db, items[0]["obra_id"]) if items else "ambos"
    gantt_html = gantt_svg(items_con_demoras, interactive=interactive, corte=corte, turnos=turnos) if items else "<p class='subtitle'>Todavía no hay ítems cargados.</p>"
    curve_html = curve_svg(items_con_avances, corte=corte, turnos=turnos) if items_con_avances else "<p class='subtitle'>No hay tareas que cuenten para el avance de la obra.</p>"
    if items_con_bombas:
        carga_plan_html = carga_diaria_planificada_svg(items_con_bombas)
        carga_real_html = carga_diaria_real_svg(items_con_bombas, corte=corte)
    else:
        carga_plan_html = carga_real_html = "<p class='subtitle'>Todavía no hay ítems cargados.</p>"
    return gantt_html, curve_html, carga_plan_html, carga_real_html


# --disable-dev-shm-usage: en Docker /dev/shm mide 64 MB y Chromium se queda
# sin memoria compartida con muchas fotos (quedaban imágenes rotas en el PDF).
CHROMIUM_ARGS = ["--disable-dev-shm-usage", "--disable-gpu"]


def _esperar_imagenes(page):
    """Espera a que todas las imágenes estén cargadas y decodificadas; las que
    fallaron se vuelven a pedir (hasta 3 intentos) antes de generar el PDF."""
    try:
        page.evaluate("""async () => {
          const esperar = (img) => new Promise((ok) => {
            if (img.complete) return ok();
            img.addEventListener('load', ok, { once: true });
            img.addEventListener('error', ok, { once: true });
            setTimeout(ok, 30000);
          });
          for (let intento = 1; intento <= 3; intento++) {
            const imgs = Array.from(document.images);
            await Promise.all(imgs.map(esperar));
            const rotas = imgs.filter((i) => !i.naturalWidth);
            if (!rotas.length) break;
            rotas.forEach((i) => {
              const u = new URL(i.src, location.href);
              u.searchParams.set('reintento', String(intento));
              i.src = u.toString();
            });
            await new Promise((r) => setTimeout(r, 500));
          }
          await Promise.all(Array.from(document.images).map((i) => i.decode ? i.decode().catch(() => {}) : null));
        }""")
    except Exception:
        app.logger.exception("Error esperando las imágenes del PDF")


def render_pdf(html_url, out_path):
    """Renderiza una URL interna a PDF usando Chromium headless (Playwright para Python).
    Usa el paquete `playwright` de pip directamente, sin depender de Node ni de
    rutas específicas de una máquina — así funciona igual en el entorno de
    desarrollo y en el hosting de producción."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(args=CHROMIUM_ARGS)
        page = browser.new_page()
        page.goto(html_url, wait_until="networkidle", timeout=180000)
        _esperar_imagenes(page)
        page.pdf(
            path=out_path,
            format="A4",
            print_background=True,
            margin={"top": "15mm", "bottom": "15mm", "left": "12mm", "right": "12mm"},
        )
        browser.close()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def index():
    user = get_current_user()
    if user is None:
        return redirect(url_for("login"))
    return redirect(url_for("plataforma_inicio") if user["rol"] in COSESA_ROLES else url_for("cliente_dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        user = db.execute("SELECT * FROM usuarios WHERE username = ?", (username,)).fetchone()
        db.close()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            if _debe_cambiar_clave(user):
                return redirect(url_for("mi_clave"))
            nxt = request.args.get("next", "")
            if user["rol"] in COSESA_ROLES and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
                return redirect(nxt)
            return redirect(url_for("plataforma_inicio") if user["rol"] in COSESA_ROLES else url_for("cliente_dashboard"))
        flash("Usuario o contraseña incorrectos.", "error")
    return render_template("login.html")


@app.route("/mi-clave", methods=["GET", "POST"])
@login_required()
def mi_clave():
    """Cada usuario cambia su propia contraseña (el nombre de usuario no se toca)."""
    user = get_current_user()
    forzada = _debe_cambiar_clave(user)
    if request.method == "POST":
        actual = request.form.get("actual", "")
        nueva = request.form.get("nueva", "")
        repetir = request.form.get("repetir", "")
        if not check_password_hash(user["password_hash"], actual):
            flash("La contraseña actual no es correcta.", "error")
        elif len(nueva) < 6:
            flash("La contraseña nueva tiene que tener al menos 6 caracteres.", "error")
        elif nueva != repetir:
            flash("Las dos contraseñas nuevas no coinciden.", "error")
        elif nueva == actual:
            flash("La contraseña nueva tiene que ser distinta de la actual.", "error")
        else:
            db = get_db()
            db.execute("UPDATE usuarios SET password_hash = ?, cambiar_clave = 0 WHERE id = ?",
                       (generate_password_hash(nueva), user["id"]))
            db.commit()
            db.close()
            flash("Listo: cambiaste tu contraseña.", "success")
            return redirect(url_for("plataforma_inicio") if user["rol"] in COSESA_ROLES else url_for("cliente_dashboard"))
    return render_template("mi_clave.html", forzada=forzada)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Lado COSESA
# ---------------------------------------------------------------------------

@app.route("/cosesa")
@cosesa_required
def cosesa_dashboard():
    db = get_db()
    user = get_current_user()
    filtro = _sql_filtro_obras(db, user)
    clientes = db.execute(
        "SELECT c.*, "
        "(SELECT COUNT(*) FROM obras o WHERE o.cliente_id = c.id" + filtro + ") AS n_obras "
        "FROM clientes c ORDER BY c.nombre"
    ).fetchall()
    if filtro and not puede("crear_obras", user):
        # Un operador con obras limitadas solo ve los clientes de sus obras.
        clientes = [c for c in clientes if c["n_obras"]]
    obras_activas = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre, "
        "(SELECT COUNT(*) FROM items i WHERE i.obra_id = o.id) AS n_items, "
        "(SELECT COALESCE(AVG(CASE WHEN i.cancelada = 1 OR (i.estado = 'finalizado' AND i.avance_pct < 100) THEN NULL ELSE i.avance_pct END),0) FROM items i WHERE i.obra_id = o.id) AS avance_prom "
        "FROM obras o JOIN clientes c ON c.id = o.cliente_id "
        "WHERE o.estado != 'finalizada'" + filtro + " ORDER BY o.creado_en DESC"
    ).fetchall()
    db.close()
    return render_template(
        "cosesa_dashboard.html", clientes=clientes, obras_activas=obras_activas,
    )


def _datos_operador_form(db):
    """Lee del formulario el alcance de obras y los permisos de un usuario COSESA."""
    obras_todas = 0 if request.form.get("obras_alcance") == "elegidas" else 1
    obra_ids = [int(x) for x in request.form.getlist("obras") if x.isdigit()]
    validas = {r["id"] for r in db.execute("SELECT id FROM obras").fetchall()}
    obra_ids = [o for o in obra_ids if o in validas]
    tildados = set(request.form.getlist("permisos"))
    claves = set()
    for m in MODULOS_PERMISOS:
        modo = request.form.get("mod_" + m["id"], "no")
        if modo in ("ver", "editar"):
            claves.add(m["ver"])
        if modo == "editar":
            claves |= {k for _g, lista in m["grupos"] for k, _l, _d in lista if k in tildados}
    permisos_txt = permisos_a_texto(claves)
    return obras_todas, obra_ids, permisos_txt


@app.route("/cosesa/usuarios/nuevo", methods=["POST"])
@admin_required
def crear_usuario_cosesa():
    nombre = request.form.get("nombre", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    rol = request.form.get("rol", "").strip()
    if rol not in ("cosesa", "cosesa_admin"):
        flash("Rol inválido.", "error")
        return redirect(url_for("cosesa_usuarios"))
    if not (nombre and username and password):
        flash("Completá nombre, usuario y contraseña.", "error")
        return redirect(url_for("cosesa_usuarios"))
    db = get_db()
    try:
        obras_todas, obra_ids, permisos_txt = _datos_operador_form(db)
        if rol == "cosesa_admin":
            obras_todas, obra_ids, permisos_txt = 1, [], None
        cur = db.execute(
            "INSERT INTO usuarios (nombre, username, password_hash, rol, obras_todas, permisos) VALUES (?, ?, ?, ?, ?, ?)",
            (nombre, username, generate_password_hash(password), rol, obras_todas, permisos_txt),
        )
        set_obras_asignadas(db, cur.lastrowid, obra_ids if not obras_todas else [])
        db.commit()
        etiqueta = "Administrador" if rol == "cosesa_admin" else "Operador"
        flash(f"Usuario {etiqueta.lower()} '{username}' creado.", "success")
    except Exception as e:
        flash(f"No se pudo crear el usuario (¿nombre de usuario repetido?): {e}", "error")
    db.close()
    return redirect(url_for("cosesa_usuarios"))


@app.route("/cosesa/usuarios/<int:usuario_id>/editar-cosesa", methods=["GET", "POST"])
@admin_required
def editar_usuario_cosesa(usuario_id):
    db = get_db()
    usuario = db.execute(
        "SELECT * FROM usuarios WHERE id = ? AND rol IN ('cosesa','cosesa_admin')", (usuario_id,)
    ).fetchone()
    if usuario is None:
        db.close()
        abort(404)
    yo = get_current_user()
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        rol = request.form.get("rol", usuario["rol"]).strip()
        if rol not in ("cosesa", "cosesa_admin"):
            rol = usuario["rol"]
        if usuario_id == yo["id"] and rol != "cosesa_admin":
            flash("No podés quitarte a vos mismo el rol de Administrador.", "error")
            rol = "cosesa_admin"
        if not (nombre and username):
            flash("Completá nombre y usuario.", "error")
            db.close()
            return redirect(url_for("editar_usuario_cosesa", usuario_id=usuario_id))
        obras_todas, obra_ids, permisos_txt = _datos_operador_form(db)
        if rol == "cosesa_admin":
            obras_todas, obra_ids = 1, []
            permisos_txt = usuario["permisos"]
        try:
            db.execute(
                "UPDATE usuarios SET nombre = ?, username = ?, rol = ?, obras_todas = ?, permisos = ? WHERE id = ?",
                (nombre, username, rol, obras_todas, permisos_txt, usuario_id),
            )
            if password:
                db.execute("UPDATE usuarios SET password_hash = ?, cambiar_clave = ? WHERE id = ?",
                           (generate_password_hash(password),
                            1 if (request.form.get("pedir_cambio") and usuario_id != yo["id"]) else 0, usuario_id))
            set_obras_asignadas(db, usuario_id, obra_ids if not obras_todas else [])
            db.commit()
            flash(f"Usuario '{username}' actualizado.", "success")
            db.close()
            return redirect(url_for("cosesa_usuarios"))
        except Exception as e:
            flash(f"No se pudo actualizar el usuario (¿nombre de usuario repetido?): {e}", "error")
    obras = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id "
        "ORDER BY c.nombre, o.estado = 'finalizada', o.nombre"
    ).fetchall()
    obras_asignadas_ids = get_obras_asignadas_ids(db, usuario_id)
    db.close()
    return render_template(
        "editar_usuario_cosesa.html", usuario=usuario, obras=obras,
        obras_asignadas_ids=obras_asignadas_ids,
        obras_todas=_col(usuario, "obras_todas") != 0,
        permisos=parse_permisos(_col(usuario, "permisos")),
        es_yo=(usuario_id == yo["id"]),
    )


@app.route("/cosesa/usuarios/<int:usuario_id>/eliminar", methods=["POST"])
@admin_required
def eliminar_usuario_cosesa(usuario_id):
    user = get_current_user()
    if usuario_id == user["id"]:
        flash("No podés eliminar tu propio usuario.", "error")
        return redirect(url_for("cosesa_usuarios"))
    db = get_db()
    objetivo = db.execute(
        "SELECT * FROM usuarios WHERE id = ? AND rol IN ('cosesa','cosesa_admin')", (usuario_id,)
    ).fetchone()
    if objetivo is None:
        abort(404)
    db.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,))
    db.commit()
    db.close()
    flash(f"Usuario '{objetivo['username']}' eliminado.", "success")
    return redirect(url_for("cosesa_usuarios"))


@app.route("/cosesa/usuarios")
@admin_required
def cosesa_usuarios():
    db = get_db()
    usuarios_cosesa = []
    for u in db.execute(
        "SELECT * FROM usuarios WHERE rol IN ('cosesa','cosesa_admin') ORDER BY rol DESC, nombre"
    ).fetchall():
        obras_u = db.execute(
            "SELECT o.id, o.nombre FROM obras o JOIN usuario_obras uo ON uo.obra_id = o.id "
            "WHERE uo.usuario_id = ? ORDER BY o.nombre", (u["id"],)
        ).fetchall()
        usuarios_cosesa.append({
            "u": u, "obras": obras_u, "todas": ve_todas_las_obras(u),
            "n_permisos": len(permisos_usuario(u)),
        })
    usuarios_cliente_rows = db.execute(
        "SELECT u.*, c.nombre AS cliente_nombre FROM usuarios u "
        "JOIN clientes c ON c.id = u.cliente_id WHERE u.rol = 'cliente' ORDER BY c.nombre, u.nombre"
    ).fetchall()
    clientes = db.execute("SELECT * FROM clientes ORDER BY nombre").fetchall()
    obras = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id "
        "ORDER BY c.nombre, o.nombre"
    ).fetchall()
    usuarios_cliente = []
    for u in usuarios_cliente_rows:
        obras_asignadas = db.execute(
            "SELECT o.id, o.nombre FROM obras o JOIN usuario_obras uo ON uo.obra_id = o.id "
            "WHERE uo.usuario_id = ? ORDER BY o.nombre", (u["id"],)
        ).fetchall()
        usuarios_cliente.append({"u": u, "obras": obras_asignadas})
    db.close()
    backup_configurado = bool(os.environ.get("GITHUB_BACKUP_TOKEN") and os.environ.get("GITHUB_BACKUP_REPO"))
    return render_template(
        "cosesa_usuarios.html", usuarios_cosesa=usuarios_cosesa,
        usuarios_cliente=usuarios_cliente, clientes=clientes, obras=obras,
        backup_configurado=backup_configurado, backup_estado=estado_backup(),
    )


@app.route("/cosesa/backup-ahora", methods=["POST"])
@admin_required
def backup_ahora_route():
    if backup_en_segundo_plano():
        flash("Backup iniciado. Tarda unos segundos (la primera vez, unos minutos, porque sube las fotos). "
              "Recargá esta página para ver el resultado abajo, en Copia de seguridad.", "success")
    else:
        flash("Ya hay un backup en curso. Recargá la página en un rato para ver el resultado.", "success")
    return redirect(url_for("cosesa_usuarios") + "#copia-seguridad")


@app.route("/cosesa/usuarios/<int:usuario_id>/editar", methods=["GET", "POST"])
@admin_required
def editar_usuario_cliente(usuario_id):
    db = get_db()
    usuario = db.execute("SELECT * FROM usuarios WHERE id = ? AND rol = 'cliente'", (usuario_id,)).fetchone()
    if usuario is None:
        db.close()
        abort(404)
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        cliente_id = request.form.get("cliente_id", type=int)
        obra_ids = [int(x) for x in request.form.getlist("obras") if x.isdigit()]
        secciones_txt = secciones_a_texto(request.form.getlist("secciones"))
        if not (nombre and username and cliente_id):
            flash("Completá nombre, usuario y cliente.", "error")
            db.close()
            return redirect(url_for("editar_usuario_cliente", usuario_id=usuario_id))
        try:
            if password:
                db.execute(
                    "UPDATE usuarios SET nombre = ?, username = ?, cliente_id = ?, secciones = ?, password_hash = ?, cambiar_clave = ? WHERE id = ?",
                    (nombre, username, cliente_id, secciones_txt, generate_password_hash(password),
                     1 if request.form.get("pedir_cambio") else 0, usuario_id),
                )
            else:
                db.execute(
                    "UPDATE usuarios SET nombre = ?, username = ?, cliente_id = ?, secciones = ? WHERE id = ?",
                    (nombre, username, cliente_id, secciones_txt, usuario_id),
                )
            obras_validas = {
                r["id"] for r in db.execute(
                    "SELECT id FROM obras WHERE cliente_id = ?", (cliente_id,)
                ).fetchall()
            }
            set_obras_asignadas(db, usuario_id, [oid for oid in obra_ids if oid in obras_validas])
            db.commit()
            flash(f"Usuario '{username}' actualizado.", "success")
            db.close()
            return redirect(url_for("cosesa_usuarios"))
        except Exception as e:
            flash(f"No se pudo actualizar el usuario (¿nombre de usuario repetido?): {e}", "error")
    clientes = db.execute("SELECT * FROM clientes ORDER BY nombre").fetchall()
    obras = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id "
        "ORDER BY c.nombre, o.nombre"
    ).fetchall()
    obras_asignadas_ids = get_obras_asignadas_ids(db, usuario_id)
    db.close()
    return render_template(
        "editar_usuario_cliente.html", usuario=usuario, clientes=clientes, obras=obras,
        obras_asignadas_ids=obras_asignadas_ids,
        permisos=parse_secciones(usuario["secciones"]),
    )


@app.route("/cosesa/usuarios/<int:usuario_id>/eliminar_cliente", methods=["POST"])
@admin_required
def eliminar_usuario_cliente(usuario_id):
    db = get_db()
    objetivo = db.execute("SELECT * FROM usuarios WHERE id = ? AND rol = 'cliente'", (usuario_id,)).fetchone()
    if objetivo is None:
        db.close()
        abort(404)
    db.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,))
    db.commit()
    db.close()
    flash(f"Usuario '{objetivo['username']}' eliminado.", "success")
    return redirect(url_for("cosesa_usuarios"))


@app.route("/cosesa/clientes/nuevo", methods=["POST"])
@admin_required
def crear_cliente():
    nombre = request.form.get("nombre", "").strip()
    cuit = request.form.get("cuit", "").strip()
    contacto = request.form.get("contacto", "").strip()
    if not nombre:
        flash("El nombre del cliente es obligatorio.", "error")
        return redirect(url_for("cosesa_dashboard"))
    db = get_db()
    cur = db.execute(
        "INSERT INTO clientes (nombre, cuit, contacto) VALUES (?, ?, ?)",
        (nombre, cuit, contacto),
    )
    cliente_id = cur.lastrowid
    db.commit()
    db.close()
    flash(f"Cliente '{nombre}' creado.", "success")
    return redirect(url_for("cosesa_cliente_detail", cliente_id=cliente_id))


@app.route("/cosesa/clientes/<int:cliente_id>")
@cosesa_required
def cosesa_cliente_detail(cliente_id):
    db = get_db()
    cliente = db.execute("SELECT * FROM clientes WHERE id = ?", (cliente_id,)).fetchone()
    if cliente is None:
        abort(404)
    user = get_current_user()
    filtro = _sql_filtro_obras(db, user)
    obras = db.execute(
        "SELECT o.*, "
        "(SELECT COUNT(*) FROM items i WHERE i.obra_id = o.id) AS n_items, "
        "(SELECT COALESCE(AVG(CASE WHEN i.cancelada = 1 OR (i.estado = 'finalizado' AND i.avance_pct < 100) THEN NULL ELSE i.avance_pct END),0) FROM items i WHERE i.obra_id = o.id) AS avance_prom "
        "FROM obras o WHERE o.cliente_id = ?" + filtro + " ORDER BY o.creado_en DESC",
        (cliente_id,),
    ).fetchall()
    if filtro and not obras and not puede("crear_obras", user):
        db.close()
        abort(403)
    usuarios_cliente = db.execute(
        "SELECT * FROM usuarios WHERE cliente_id = ? AND rol = 'cliente'", (cliente_id,)
    ).fetchall()
    db.close()
    return render_template(
        "cosesa_cliente_detail.html", cliente=cliente, obras=obras, usuarios_cliente=usuarios_cliente
    )


@app.route("/cosesa/clientes/<int:cliente_id>/usuarios/nuevo", methods=["POST"])
@admin_required
def crear_usuario_cliente(cliente_id):
    nombre = request.form.get("nombre", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    obra_ids = [int(x) for x in request.form.getlist("obras") if x.isdigit()]
    secciones_txt = secciones_a_texto(request.form.getlist("secciones"))
    volver = request.form.get("volver") or "cliente"
    destino = (
        url_for("cosesa_usuarios")
        if volver == "usuarios"
        else url_for("cosesa_cliente_detail", cliente_id=cliente_id)
    )
    if not (nombre and username and password):
        flash("Completá nombre, usuario y contraseña.", "error")
        return redirect(destino)
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO usuarios (nombre, username, password_hash, rol, cliente_id, secciones) "
            "VALUES (?, ?, ?, 'cliente', ?, ?)",
            (nombre, username, generate_password_hash(password), cliente_id, secciones_txt),
        )
        usuario_id = cur.lastrowid
        # Solo se asignan obras que efectivamente pertenecen a este cliente.
        obras_validas = {
            r["id"] for r in db.execute(
                "SELECT id FROM obras WHERE cliente_id = ?", (cliente_id,)
            ).fetchall()
        }
        set_obras_asignadas(db, usuario_id, [oid for oid in obra_ids if oid in obras_validas])
        db.commit()
        flash(f"Usuario de acceso '{username}' creado para el cliente.", "success")
    except Exception as e:
        flash(f"No se pudo crear el usuario (¿nombre de usuario repetido?): {e}", "error")
    db.close()
    return redirect(destino)


@app.route("/cosesa/clientes/<int:cliente_id>/obras/nueva", methods=["POST"])
@cosesa_required
def crear_obra(cliente_id):
    nombre = request.form.get("nombre", "").strip()
    descripcion = request.form.get("descripcion", "").strip()
    ubicacion = request.form.get("ubicacion", "").strip()
    fecha_inicio = request.form.get("fecha_inicio") or None
    fecha_fin_estimada = request.form.get("fecha_fin_estimada") or None
    turnos = norm_turnos(request.form.get("turnos"))
    if not nombre:
        flash("El nombre de la obra es obligatorio.", "error")
        return redirect(url_for("cosesa_cliente_detail", cliente_id=cliente_id))
    db = get_db()
    cur = db.execute(
        "INSERT INTO obras (cliente_id, nombre, descripcion, ubicacion, fecha_inicio, fecha_fin_estimada, estado, turnos) "
        "VALUES (?, ?, ?, ?, ?, ?, 'en_curso', ?)",
        (cliente_id, nombre, descripcion, ubicacion, fecha_inicio, fecha_fin_estimada, turnos),
    )
    obra_id = cur.lastrowid
    user = get_current_user()
    if not ve_todas_las_obras(user):
        # El operador con obras limitadas queda asignado a la obra que creó.
        db.execute("INSERT OR IGNORE INTO usuario_obras (usuario_id, obra_id) VALUES (?, ?)", (user["id"], obra_id))
    db.commit()
    db.close()
    flash(f"Obra '{nombre}' creada.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/obras/<int:obra_id>")
@cosesa_required
def cosesa_obra_detail(obra_id):
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id "
        "WHERE o.id = ?", (obra_id,)
    ).fetchone()
    if obra is None:
        abort(404)
    items = items_obra_con_horas(db, obra_id)
    # Los controles del cronograma (−/+ de avance y reordenar) solo para quien puede usarlos.
    interactivo = puede("avance") and puede("editar_tareas")
    gantt_html, curve_html, carga_plan_html, carga_real_html = build_obra_charts(db, items, interactive=interactivo)
    certificados = db.execute(
        "SELECT * FROM certificados WHERE obra_id = ? ORDER BY subida_en DESC", (obra_id,)
    ).fetchall()
    db.close()
    return render_template(
        "cosesa_obra_detail.html", obra=obra, items=items, gantt_html=gantt_html, curve_html=curve_html,
        carga_plan_html=carga_plan_html, carga_real_html=carga_real_html,
        certificados=certificados,
    )


@app.route("/cosesa/obras/<int:obra_id>/certificados/nuevo", methods=["POST"])
@cosesa_required
def subir_certificado(obra_id):
    db = get_db()
    obra = db.execute("SELECT id FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    db.close()
    user = get_current_user()
    archivo = request.files.get("certificado")
    saved = save_certificado(obra_id, archivo, user["id"])
    if saved:
        flash("Certificado cargado correctamente.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/certificados/<int:cert_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_certificado(cert_id):
    db = get_db()
    cert = db.execute("SELECT * FROM certificados WHERE id = ?", (cert_id,)).fetchone()
    if cert is None:
        abort(404)
    obra_id = cert["obra_id"]
    ruta = os.path.join(UPLOAD_DIR, cert["filename"])
    db.execute("DELETE FROM certificados WHERE id = ?", (cert_id,))
    db.commit()
    db.close()
    if os.path.exists(ruta):
        try:
            os.remove(ruta)
        except OSError:
            pass
    flash("Certificado eliminado.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


def _dt_local(valor):
    """Valor para un <input type="datetime-local"> (acepta fecha sola o con hora)."""
    if not valor:
        return ""
    valor = valor.replace(" ", "T")
    return valor if "T" in valor else valor + "T00:00"


@app.route("/cosesa/obras/<int:obra_id>/editar", methods=["GET", "POST"])
@cosesa_required
def editar_obra(obra_id):
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        db.close()
        abort(404)
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        if not nombre:
            flash("El nombre de la obra es obligatorio.", "error")
            db.close()
            return redirect(url_for("editar_obra", obra_id=obra_id))
        estado = request.form.get("estado", obra["estado"])
        if estado not in ("planificada", "en_curso", "finalizada"):
            estado = obra["estado"]
        db.execute(
            "UPDATE obras SET nombre = ?, descripcion = ?, ubicacion = ?, fecha_inicio = ?, "
            "fecha_fin_estimada = ?, estado = ?, turnos = ? WHERE id = ?",
            (
                nombre, request.form.get("descripcion", "").strip(), request.form.get("ubicacion", "").strip(),
                request.form.get("fecha_inicio") or None, request.form.get("fecha_fin_estimada") or None,
                estado, norm_turnos(request.form.get("turnos")), obra_id,
            ),
        )
        db.commit()
        # Cambiar los turnos cambia las horas de trabajo: se recalculan las horas hombre/máquina.
        if norm_turnos(request.form.get("turnos")) != norm_turnos(obra["turnos"] if "turnos" in obra.keys() else None):
            for it in db.execute("SELECT id FROM items WHERE obra_id = ?", (obra_id,)).fetchall():
                recompute_item_horas(db, it["id"], persistir=True)
        db.close()
        flash("Datos de la obra actualizados.", "success")
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))
    db.close()
    return render_template(
        "editar_obra.html", obra=obra, fecha_inicio=_dt_local(obra["fecha_inicio"]),
        fecha_fin=_dt_local(obra["fecha_fin_estimada"]), turnos_obra=TURNOS_OBRA,
    )


@app.route("/cosesa/obras/<int:obra_id>/finalizar", methods=["POST"])
@cosesa_required
def finalizar_obra(obra_id):
    db = get_db()
    db.execute("UPDATE obras SET estado = 'finalizada' WHERE id = ?", (obra_id,))
    db.commit()
    db.close()
    flash("Obra marcada como finalizada.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/obras/<int:obra_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_obra(obra_id):
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    cliente_id = obra["cliente_id"]
    db.execute("DELETE FROM obras WHERE id = ?", (obra_id,))
    db.commit()
    db.close()
    flash(f"Obra '{obra['nombre']}' eliminada, junto con sus ítems, fotos y avances.", "success")
    return redirect(url_for("cosesa_cliente_detail", cliente_id=cliente_id))


@app.route("/cosesa/items/<int:item_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    obra_id = item["obra_id"]
    db.execute("DELETE FROM items WHERE id = ?", (item_id,))
    db.commit()
    db.close()
    flash(f"Ítem '{item['nombre']}' eliminado.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/obras/<int:obra_id>/items/nuevo", methods=["POST"])
@cosesa_required
def crear_item(obra_id):
    nombre = request.form.get("nombre", "").strip()
    descripcion = request.form.get("descripcion", "").strip()
    tag_equipo = request.form.get("tag_equipo", "").strip()
    observaciones = request.form.get("observaciones", "").strip()
    fecha_inicio = request.form.get("fecha_inicio") or None
    fecha_inicio_plan = request.form.get("fecha_inicio_plan") or None
    fecha_fin_plan = request.form.get("fecha_fin_plan") or None
    if not nombre:
        flash("El nombre del ítem/equipo es obligatorio.", "error")
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))
    db = get_db()
    cur = db.execute(
        "INSERT INTO items (obra_id, nombre, descripcion, tag_equipo, fecha_inicio, fecha_inicio_plan, fecha_fin_plan, estado, observaciones, orden) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'pendiente', ?, (SELECT COALESCE(MAX(orden), 0) + 1 FROM items WHERE obra_id = ?))",
        (obra_id, nombre, descripcion, tag_equipo, fecha_inicio, fecha_inicio_plan, fecha_fin_plan, observaciones, obra_id),
    )
    crear_personal_default(db, cur.lastrowid)
    db.commit()
    db.close()
    flash(f"Ítem '{nombre}' agregado.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/obras/<int:obra_id>/orden-items", methods=["POST"])
@cosesa_required
def guardar_orden_items(obra_id):
    """Guarda el orden manual de las filas del cronograma (arrastrar y soltar).
    Recibe {"orden": [id_item, id_item, ...]} con los ítems en el orden deseado."""
    data = request.get_json(silent=True) or {}
    orden = data.get("orden")
    if not isinstance(orden, list):
        return jsonify({"ok": False, "error": "Formato inválido"}), 400
    try:
        orden = [int(x) for x in orden]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Formato inválido"}), 400
    db = get_db()
    ids_obra = {r["id"] for r in db.execute("SELECT id FROM items WHERE obra_id = ?", (obra_id,)).fetchall()}
    if not ids_obra:
        db.close()
        abort(404)
    if len(set(orden)) != len(orden) or not set(orden) <= ids_obra:
        db.close()
        return jsonify({"ok": False, "error": "Los ítems no pertenecen a la obra"}), 400
    # Los ítems que no vinieron en la lista (por si se cargó uno nuevo mientras
    # se arrastraba) quedan al final, en su orden actual.
    resto = [r["id"] for r in db.execute(
        "SELECT id FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)).fetchall()
        if r["id"] not in set(orden)]
    for pos, item_id in enumerate(orden + resto, start=1):
        db.execute("UPDATE items SET orden = ? WHERE id = ? AND obra_id = ?", (pos, item_id, obra_id))
    db.commit()
    db.close()
    return jsonify({"ok": True})


@app.route("/cosesa/obras/<int:obra_id>/plantilla-cronograma.xlsx")
@cosesa_required
def descargar_plantilla_cronograma(obra_id):
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    items_existentes = db.execute(
        "SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)
    ).fetchall()
    db.close()
    buf = generar_plantilla_cronograma(items_existentes)
    nombre_archivo = f"cronograma_{obra['nombre'][:30]}.xlsx".replace(" ", "_")
    return send_file(
        buf, as_attachment=True, download_name=nombre_archivo,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/cosesa/obras/<int:obra_id>/plantilla-reales.xlsx")
@cosesa_required
def descargar_plantilla_reales(obra_id):
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    items_existentes = db.execute(
        "SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)
    ).fetchall()
    demoras_por_item = {}
    for it in items_existentes:
        demoras_por_item[it["id"]] = db.execute(
            "SELECT * FROM demoras WHERE item_id = ? ORDER BY fecha_inicio", (it["id"],)
        ).fetchall()
    db.close()
    buf = generar_plantilla_reales(items_existentes, demoras_por_item)
    nombre_archivo = f"tiempos_reales_{obra['nombre'][:30]}.xlsx".replace(" ", "_")
    return send_file(
        buf, as_attachment=True, download_name=nombre_archivo,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/cosesa/obras/<int:obra_id>/importar-cronograma", methods=["POST"])
@cosesa_required
def importar_cronograma_excel(obra_id):
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        flash("Elegí un archivo .xlsx de cronograma para importar.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))
    if not archivo.filename.lower().endswith(".xlsx"):
        flash("El archivo debe ser un Excel (.xlsx) generado con la plantilla de cronograma.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))

    try:
        tareas, errores = leer_cronograma(archivo)
    except Exception:
        flash("No se pudo leer el archivo. Verificá que sea un .xlsx válido basado en la plantilla.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))

    items_existentes = db.execute(
        "SELECT id, nombre, tag_equipo FROM items WHERE obra_id = ?", (obra_id,)
    ).fetchall()
    # Una tarea se identifica por TAG + NOMBRE: varias tareas pueden compartir tag.
    clave_a_id = {}
    por_tag = {}
    for i in items_existentes:
        clave_a_id.setdefault((norm_clave(i["tag_equipo"]), norm_clave(i["nombre"])), i["id"])
        if i["tag_equipo"]:
            por_tag.setdefault(norm_clave(i["tag_equipo"]), []).append(i["id"])
    filas_por_tag = {}
    for t in tareas:
        if t["tag"]:
            filas_por_tag[norm_clave(t["tag"])] = filas_por_tag.get(norm_clave(t["tag"]), 0) + 1
    usados = set()

    creados, actualizados = 0, 0
    for t in tareas:
        tagk = norm_clave(t["tag"])
        existente_id = clave_a_id.get((tagk, norm_clave(t["nombre"])))
        if existente_id in usados:
            existente_id = None
        if existente_id:
            db.execute(
                "UPDATE items SET nombre=?, descripcion=?, fecha_inicio_plan=?, fecha_fin_plan=? WHERE id=?",
                (t["nombre"], t["descripcion"], t["fecha_inicio_plan"], t["fecha_fin_plan"], existente_id),
            )
            usados.add(existente_id)
            actualizados += 1
        else:
            cur = db.execute(
                "INSERT INTO items (obra_id, nombre, descripcion, tag_equipo, fecha_inicio_plan, fecha_fin_plan, estado, orden) "
                "VALUES (?,?,?,?,?,?,'pendiente', (SELECT COALESCE(MAX(orden), 0) + 1 FROM items WHERE obra_id = ?))",
                (obra_id, t["nombre"], t["descripcion"], t["tag"], t["fecha_inicio_plan"], t["fecha_fin_plan"], obra_id),
            )
            crear_personal_default(db, cur.lastrowid)
            clave_a_id[(tagk, norm_clave(t["nombre"]))] = cur.lastrowid
            usados.add(cur.lastrowid)
            creados += 1

    db.commit()
    db.close()

    flash(f"Cronograma importado: {creados} tarea(s) nueva(s), {actualizados} actualizada(s).", "success")
    if errores:
        flash(f"{len(errores)} fila(s) se saltearon: " + " | ".join(errores[:8]) + (" ..." if len(errores) > 8 else ""), "error")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/obras/<int:obra_id>/importar-reales", methods=["POST"])
@cosesa_required
def importar_reales_excel(obra_id):
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    if obra is None:
        abort(404)
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        flash("Elegí un archivo .xlsx de tiempos reales para importar.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))
    if not archivo.filename.lower().endswith(".xlsx"):
        flash("El archivo debe ser un Excel (.xlsx) generado con la plantilla de tiempos reales.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))

    try:
        filas, errores = leer_reales(archivo)
    except Exception:
        flash("No se pudo leer el archivo. Verificá que sea un .xlsx válido basado en la plantilla.", "error")
        db.close()
        return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))

    items_existentes = db.execute(
        "SELECT id, nombre, tag_equipo, fecha_inicio, fecha_fin, avance_pct FROM items WHERE obra_id = ?", (obra_id,)
    ).fetchall()
    por_clave = {(norm_clave(i["tag_equipo"]), norm_clave(i["nombre"])): i for i in items_existentes}
    por_tag = {}
    por_nombre_sin_tag = {}
    for i in items_existentes:
        if i["tag_equipo"]:
            por_tag.setdefault(norm_clave(i["tag_equipo"]), []).append(i)
        else:
            por_nombre_sin_tag[norm_clave(i["nombre"])] = i

    items_actualizados, demoras_creadas, demoras_repetidas = 0, 0, 0
    ya_tocados = set()
    for f in filas:
        tagk, nomk = norm_clave(f["tag"]), norm_clave(f["nombre"])
        item = None
        if nomk:
            item = por_clave.get((tagk, nomk)) or (por_nombre_sin_tag.get(nomk) if not tagk else None)
        if not item and tagk:
            cand = por_tag.get(tagk, [])
            if len(cand) == 1 and not nomk:
                item = cand[0]
            elif len(cand) > 1 and not nomk:
                errores.append(f"Tiempos reales: el tag '{f['tag']}' tiene {len(cand)} tareas; completá la columna nombre. Se saltea.")
                continue
        if not item:
            errores.append(f"Tiempos reales: no se encontró la tarea '{f['nombre'] or ''}' con tag '{f['tag']}', se saltea.")
            continue

        if f["fecha_inicio"] or f["fecha_fin"]:
            fecha_inicio = f["fecha_inicio"] or item["fecha_inicio"]
            fecha_fin = f["fecha_fin"] or item["fecha_fin"]
            estado = "pendiente"
            if fecha_fin:
                estado = "finalizado"
            elif fecha_inicio:
                estado = "en_curso"
            db.execute(
                "UPDATE items SET fecha_inicio=?, fecha_fin=?, estado=? WHERE id=?",
                (fecha_inicio, fecha_fin, estado, item["id"]),
            )
            if item["id"] not in ya_tocados:
                items_actualizados += 1
                ya_tocados.add(item["id"])

        if f["demora_inicio"] and f["demora_fin"]:
            ya_existe = db.execute(
                "SELECT 1 FROM demoras WHERE item_id = ? AND fecha_inicio = ? AND fecha_fin = ? LIMIT 1",
                (item["id"], f["demora_inicio"], f["demora_fin"]),
            ).fetchone()
            if ya_existe:
                demoras_repetidas += 1
            else:
                db.execute(
                    "INSERT INTO demoras (item_id, fecha_inicio, fecha_fin, motivo) VALUES (?,?,?,?)",
                    (item["id"], f["demora_inicio"], f["demora_fin"], f["motivo_demora"]),
                )
                demoras_creadas += 1

    db.commit()
    db.close()

    resumen = (
        f"Tiempos reales importados: {items_actualizados} tarea(s) actualizada(s), "
        f"{demoras_creadas} demora(s) cargada(s)"
        + (f", {demoras_repetidas} demora(s) ya existente(s) omitida(s)." if demoras_repetidas else ".")
    )
    flash(resumen, "success")
    if errores:
        flash(f"{len(errores)} fila(s) se saltearon: " + " | ".join(errores[:8]) + (" ..." if len(errores) > 8 else ""), "error")
    return redirect(url_for("cosesa_obra_detail", obra_id=obra_id))


@app.route("/cosesa/items/<int:item_id>/editar", methods=["POST"])
@cosesa_required
def editar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    nombre = request.form.get("nombre", "").strip()
    tag_equipo = request.form.get("tag_equipo", "").strip()
    descripcion = request.form.get("descripcion", "").strip()
    if not nombre:
        flash("El nombre del ítem/equipo es obligatorio.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    db.execute(
        "UPDATE items SET nombre = ?, tag_equipo = ?, descripcion = ? WHERE id = ?",
        (nombre, tag_equipo, descripcion, item_id),
    )
    db.commit()
    db.close()
    flash("Datos del ítem actualizados.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>")
@cosesa_required
def cosesa_item_detail(item_id):
    db = get_db()
    item = db.execute(
        "SELECT i.*, o.id AS obra_id, o.nombre AS obra_nombre, o.cliente_id, c.nombre AS cliente_nombre "
        "FROM items i JOIN obras o ON o.id = i.obra_id JOIN clientes c ON c.id = o.cliente_id "
        "WHERE i.id = ?", (item_id,)
    ).fetchone()
    if item is None:
        abort(404)
    avances = db.execute(
        "SELECT a.*, u.nombre AS usuario_nombre FROM avance_log a "
        "LEFT JOIN usuarios u ON u.id = a.usuario_id "
        "WHERE a.item_id = ? ORDER BY a.fecha DESC, a.id DESC", (item_id,)
    ).fetchall()
    fotos_todas = db.execute("SELECT * FROM fotos WHERE item_id = ? ORDER BY subida_en DESC", (item_id,)).fetchall()
    fotos = [f for f in fotos_todas if f["tipo"] != "certificado_lavado"]
    fotos_checklist = [f for f in fotos_todas if f["tipo"] == "certificado_lavado"]
    todas_las_demoras = db.execute(
        "SELECT * FROM demoras WHERE item_id = ? ORDER BY fecha_inicio", (item_id,)
    ).fetchall()
    total_demoras_min = sum(demora_minutos(d) for d in todas_las_demoras)
    pausa_actual = db.execute(
        "SELECT * FROM demoras WHERE item_id = ? AND fecha_fin IS NULL ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    # La demora todavía abierta (pausa en curso) se maneja con los botones de
    # pausar/reanudar, no desde la lista genérica de demoras editables.
    demoras = list(todas_las_demoras)
    checklist = get_or_create_checklist(db, item_id)
    checklist_puntos = get_checklist_puntos(db, item_id)
    piezas = db.execute(
        "SELECT * FROM piezas_lavado WHERE item_id = ? ORDER BY creado_en", (item_id,)
    ).fetchall()
    personal = get_personal(db, item_id)
    subtareas = get_subtareas(db, item_id)
    horas = recompute_item_horas(db, item_id, persistir=False)
    pausas_plan = get_pausas_plan(db, item_id)
    item = db.execute(
        "SELECT i.*, o.id AS obra_id, o.nombre AS obra_nombre, o.cliente_id, c.nombre AS cliente_nombre "
        "FROM items i JOIN obras o ON o.id = i.obra_id JOIN clientes c ON c.id = o.cliente_id "
        "WHERE i.id = ?", (item_id,)
    ).fetchone()
    db.close()
    return render_template(
        "cosesa_item_detail.html", item=item, avances=avances, fotos=fotos, today=now_local_str(),
        demoras=demoras, total_demoras=fmt_duracion(total_demoras_min), pausa_actual=pausa_actual,
        checklist=checklist, checklist_puntos=checklist_puntos, checklist_estados=CHECKLIST_ESTADOS,
        fotos_checklist=fotos_checklist, piezas=piezas, piezas_sugeridas=PIEZAS_SUGERIDAS,
        personal=personal, cargos_personal=CARGOS_PERSONAL, turnos=TURNOS, horas=horas,
        subtareas=subtareas, pausas_plan=pausas_plan,
    )


@app.route("/cosesa/items/<int:item_id>/avance", methods=["POST"])
@cosesa_required
def registrar_avance(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)

    avance_pct = int(request.form.get("avance_pct", item["avance_pct"]))
    avance_pct = max(0, min(100, avance_pct))
    comentario = request.form.get("comentario", "").strip()
    fecha = request.form.get("fecha") or now_local_str()
    user = get_current_user()

    db.execute(
        "INSERT INTO avance_log (item_id, fecha, avance_pct, comentario, usuario_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (item_id, fecha, avance_pct, comentario, user["id"]),
    )

    fecha_inicio = item["fecha_inicio"]
    fecha_fin = item["fecha_fin"]
    if avance_pct >= 100:
        nuevo_estado = "finalizado"
        # La fecha de fin REAL es la que se escribió en su campo ("Fechas reales").
        # Solo si todavía no se cargó ninguna se usa la del registro de avance.
        fecha_fin = item["fecha_fin"] or fecha
    elif avance_pct > 0:
        nuevo_estado = "en_curso"
        fecha_inicio = fecha_inicio or fecha
        # Si la tarea ya estaba finalizada y el avance bajó de 100%, se está
        # reabriendo: ahí sí hay que borrar la fecha de fin real, porque ya
        # no está terminada. Si NO estaba finalizada, no se toca la fecha de
        # fin real que se haya cargado a mano (por ejemplo, planificando el
        # cierre con anticipación) — antes se borraba siempre, y eso hacía
        # que el cronograma "retrocediera" cada vez que se sumaba avance.
        if item["estado"] == "finalizado":
            fecha_fin = None
    else:
        nuevo_estado = "pendiente"

    db.execute(
        "UPDATE items SET avance_pct = ?, estado = ?, fecha_inicio = ?, fecha_fin = ? WHERE id = ?",
        (avance_pct, nuevo_estado, fecha_inicio, fecha_fin, item_id),
    )
    db.commit()
    # Las horas hombre/máquina se recalculan solas: horas de trabajo (real - demoras) x personal/bombas asignados.
    recompute_item_horas(db, item_id)
    db.close()

    # Fotos de progreso opcionales junto con el avance
    for foto_progreso in request.files.getlist("foto_progreso"):
        if foto_progreso and foto_progreso.filename:
            save_photo(item_id, foto_progreso, "progreso", comentario, user["id"])

    flash("Avance registrado.", "success")
    if request.form.get("volver") == "obra":
        return redirect(url_for("cosesa_obra_detail", obra_id=item["obra_id"]))
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/pausar", methods=["POST"])
@cosesa_required
def pausar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    if item["estado"] != "en_curso":
        flash("Solo se puede pausar una tarea que esté en curso.", "error")
    elif item["pausado_en"]:
        flash("Esta tarea ya está pausada.", "error")
    else:
        motivo = request.form.get("motivo", "").strip()
        if not motivo:
            flash("Contá brevemente el motivo de la pausa.", "error")
        else:
            user = get_current_user()
            ahora = now_local_str()
            db.execute(
                "INSERT INTO demoras (item_id, fecha_inicio, fecha_fin, motivo, usuario_id) "
                "VALUES (?, ?, NULL, ?, ?)",
                (item_id, ahora, motivo, user["id"]),
            )
            db.execute("UPDATE items SET pausado_en = ? WHERE id = ?", (ahora, item_id))
            db.commit()
            recompute_item_horas(db, item_id)
            flash("Tarea pausada. Deja de sumar horas hombre y horas máquina hasta que la reanudes.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/reanudar", methods=["POST"])
@cosesa_required
def reanudar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    demora_abierta = db.execute(
        "SELECT * FROM demoras WHERE item_id = ? AND fecha_fin IS NULL ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if not item["pausado_en"] and demora_abierta is None:
        flash("Esta tarea no está pausada.", "error")
    else:
        ahora = now_local_str()
        db.execute("UPDATE demoras SET fecha_fin = ? WHERE item_id = ? AND fecha_fin IS NULL", (ahora, item_id))
        db.execute("UPDATE items SET pausado_en = NULL WHERE id = ?", (item_id,))
        db.commit()
        recompute_item_horas(db, item_id)
        flash("Tarea reanudada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/finalizar", methods=["POST"])
@cosesa_required
def finalizar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    if item["estado"] == "finalizado":
        flash("Esta tarea ya estaba finalizada.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))

    user = get_current_user()
    ahora = now_local_str()
    # Si estaba pausada, cerramos la pausa abierta para que no quede un hueco sin fin.
    demora_abierta = db.execute(
        "SELECT * FROM demoras WHERE item_id = ? AND fecha_fin IS NULL ORDER BY id DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if demora_abierta:
        db.execute("UPDATE demoras SET fecha_fin = ? WHERE item_id = ? AND fecha_fin IS NULL", (ahora, item_id))
    fecha_inicio = item["fecha_inicio"] or ahora
    db.execute(
        "UPDATE items SET estado = 'finalizado', fecha_inicio = ?, fecha_fin = ?, pausado_en = NULL WHERE id = ?",
        (fecha_inicio, item["fecha_fin"] or ahora, item_id),
    )
    db.execute(
        "INSERT INTO avance_log (item_id, fecha, avance_pct, comentario, usuario_id) VALUES (?, ?, ?, ?, ?)",
        (item_id, ahora, item["avance_pct"], "Tarea finalizada manualmente, con el avance que tenía.", user["id"]),
    )
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash(f"Tarea finalizada con {item['avance_pct']}% de avance.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/cancelar", methods=["POST"])
@cosesa_required
def cancelar_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        db.close()
        abort(404)
    if item["cancelada"]:
        flash("Esta tarea ya estaba cancelada.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    user = get_current_user()
    ahora = now_local_str()
    # Cierra la demora/pausa abierta para que no quede corriendo.
    db.execute("UPDATE demoras SET fecha_fin = ? WHERE item_id = ? AND fecha_fin IS NULL", (ahora, item_id))
    if item["fecha_inicio"] and item["estado"] != "finalizado":
        # Ya había empezado: se cierra para que dejen de sumar horas.
        db.execute(
            "UPDATE items SET estado = 'finalizado', fecha_fin = ?, pausado_en = NULL, cancelada = 1 WHERE id = ?",
            (ahora, item_id),
        )
    else:
        db.execute("UPDATE items SET pausado_en = NULL, cancelada = 1 WHERE id = ?", (item_id,))
    db.execute(
        "INSERT INTO avance_log (item_id, fecha, avance_pct, comentario, usuario_id) VALUES (?, ?, ?, ?, ?)",
        (item_id, ahora, item["avance_pct"], "Tarea cancelada. No cuenta para el avance total de la obra.", user["id"]),
    )
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Tarea cancelada: ya no cuenta para el avance total de la obra.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/reabrir", methods=["POST"])
@cosesa_required
def reabrir_item(item_id):
    db = get_db()
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        db.close()
        abort(404)
    if not item_excluido(item):
        flash("Esta tarea no está cancelada ni cerrada con avance parcial.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    user = get_current_user()
    ahora = now_local_str()
    nuevo_estado = "en_curso" if item["fecha_inicio"] else "pendiente"
    db.execute(
        "UPDATE items SET cancelada = 0, estado = ?, fecha_fin = NULL, pausado_en = NULL WHERE id = ?",
        (nuevo_estado, item_id),
    )
    db.execute(
        "INSERT INTO avance_log (item_id, fecha, avance_pct, comentario, usuario_id) VALUES (?, ?, ?, ?, ?)",
        (item_id, ahora, item["avance_pct"], "Tarea reabierta. Vuelve a contar para el avance total de la obra.", user["id"]),
    )
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Tarea reabierta: vuelve a contar para el avance total de la obra.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/plan", methods=["POST"])
@cosesa_required
def actualizar_plan_item(item_id):
    fecha_inicio_plan = request.form.get("fecha_inicio_plan") or None
    fecha_fin_plan = request.form.get("fecha_fin_plan") or None
    db = get_db()
    item = db.execute("SELECT obra_id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    db.execute(
        "UPDATE items SET fecha_inicio_plan = ?, fecha_fin_plan = ? WHERE id = ?",
        (fecha_inicio_plan, fecha_fin_plan, item_id),
    )
    db.commit()
    db.close()
    flash("Cronograma planificado actualizado.", "success")
    return redirect(url_for("cosesa_obra_detail", obra_id=item["obra_id"]))


@app.route("/cosesa/items/<int:item_id>/fechas-reales", methods=["POST"])
@cosesa_required
def actualizar_fechas_reales(item_id):
    fecha_inicio = request.form.get("fecha_inicio") or None
    fecha_fin = request.form.get("fecha_fin") or None
    db = get_db()
    item = db.execute("SELECT obra_id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    db.execute(
        "UPDATE items SET fecha_inicio = ?, fecha_fin = ? WHERE id = ?",
        (fecha_inicio, fecha_fin, item_id),
    )
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Fechas reales de la tarea actualizadas.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


def _sync_pausa(db, item_id):
    """Mantiene items.pausado_en alineado con las demoras abiertas: si hay una
    demora sin fin y el ítem está en curso, el ítem figura pausado desde el
    inicio de esa demora; si no hay ninguna abierta, deja de estar pausado."""
    item = db.execute("SELECT estado FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        return
    abierta = db.execute(
        "SELECT fecha_inicio FROM demoras WHERE item_id = ? AND fecha_fin IS NULL "
        "ORDER BY fecha_inicio DESC, id DESC LIMIT 1", (item_id,)
    ).fetchone()
    if item["estado"] == "en_curso" and abierta:
        db.execute("UPDATE items SET pausado_en = ? WHERE id = ?", (abierta["fecha_inicio"], item_id))
    else:
        db.execute("UPDATE items SET pausado_en = NULL WHERE id = ?", (item_id,))


@app.route("/cosesa/items/<int:item_id>/demoras/nueva", methods=["POST"])
@cosesa_required
def agregar_demora(item_id):
    # Inicio y fin son opcionales: sin inicio arranca ahora mismo; sin fin queda
    # abierta (corre hasta la actualidad) hasta que se cierre o se edite.
    fecha_inicio = (request.form.get("fecha_inicio") or "").strip() or now_local_str()
    fecha_fin = (request.form.get("fecha_fin") or "").strip() or None
    motivo = request.form.get("motivo", "").strip()
    if fecha_fin and fecha_fin < fecha_inicio:
        flash("La fecha de fin de la demora no puede ser anterior a la de inicio.", "error")
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    db = get_db()
    item = db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    user = get_current_user()
    db.execute(
        "INSERT INTO demoras (item_id, fecha_inicio, fecha_fin, motivo, usuario_id) VALUES (?, ?, ?, ?, ?)",
        (item_id, fecha_inicio, fecha_fin, motivo, user["id"]),
    )
    _sync_pausa(db, item_id)
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Demora registrada." if fecha_fin else "Demora registrada: sigue abierta hasta que la cierres.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/demoras/<int:demora_id>/cerrar", methods=["POST"])
@cosesa_required
def cerrar_demora(demora_id):
    db = get_db()
    demora = db.execute("SELECT * FROM demoras WHERE id = ?", (demora_id,)).fetchone()
    if demora is None:
        abort(404)
    item_id = demora["item_id"]
    if not demora["fecha_fin"]:
        ahora = now_local_str()
        if ahora < demora["fecha_inicio"]:
            ahora = demora["fecha_inicio"]
        db.execute("UPDATE demoras SET fecha_fin = ? WHERE id = ?", (ahora, demora_id))
        _sync_pausa(db, item_id)
        db.commit()
        recompute_item_horas(db, item_id)
        flash("Demora cerrada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


# ---------------------------------------------------------------------------
# Pausas planificadas: tiempos en que la tarea NO se trabaja a propósito
# (cambio de frente, espera programada, etc.). No cuentan como trabajo ni como
# demora, y se ven rayadas en celeste en el cronograma.
# ---------------------------------------------------------------------------
def _leer_pausa_form():
    # Inicio vacío = empieza ahora. Fin vacío = pausa abierta, corre hasta ahora.
    ini = (request.form.get("fecha_inicio") or "").strip() or now_local_str()
    fin = (request.form.get("fecha_fin") or "").strip() or None
    motivo = request.form.get("motivo", "").strip()
    a = _parse_dt(ini)
    if not a:
        return None, "La fecha de inicio de la pausa no es válida."
    if fin:
        b = _parse_dt(fin)
        if not b:
            return None, "La fecha de fin de la pausa no es válida."
        if b <= a:
            return None, "El fin de la pausa tiene que ser posterior al inicio."
    return (ini, fin, motivo), None


@app.route("/cosesa/items/<int:item_id>/pausas-plan", methods=["POST"])
@cosesa_required
def agregar_pausa_plan(item_id):
    db = get_db()
    if db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone() is None:
        abort(404)
    datos, err = _leer_pausa_form()
    if err:
        flash(err, "error")
    else:
        db.execute("INSERT INTO pausas_plan (item_id, fecha_inicio, fecha_fin, motivo, usuario_id) VALUES (?, ?, ?, ?, ?)",
                   (item_id, *datos, get_current_user()["id"]))
        db.commit()
        recompute_item_horas(db, item_id)
        flash("Pausa planificada agregada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id) + "#pausas-plan")


@app.route("/cosesa/pausas-plan/<int:pausa_id>/editar", methods=["POST"])
@cosesa_required
def editar_pausa_plan(pausa_id):
    db = get_db()
    p = db.execute("SELECT * FROM pausas_plan WHERE id = ?", (pausa_id,)).fetchone()
    if p is None:
        abort(404)
    datos, err = _leer_pausa_form()
    if err:
        flash(err, "error")
    else:
        db.execute("UPDATE pausas_plan SET fecha_inicio = ?, fecha_fin = ?, motivo = ? WHERE id = ?", (*datos, pausa_id))
        db.commit()
        recompute_item_horas(db, p["item_id"])
        flash("Pausa planificada actualizada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=p["item_id"]) + "#pausas-plan")


@app.route("/cosesa/pausas-plan/<int:pausa_id>/cerrar", methods=["POST"])
@cosesa_required
def cerrar_pausa_plan(pausa_id):
    db = get_db()
    p = db.execute("SELECT * FROM pausas_plan WHERE id = ?", (pausa_id,)).fetchone()
    if p is None:
        abort(404)
    if not p["fecha_fin"]:
        ahora = now_local_str()
        db.execute("UPDATE pausas_plan SET fecha_fin = ? WHERE id = ?", (max(ahora, p["fecha_inicio"]), pausa_id))
        db.commit()
        recompute_item_horas(db, p["item_id"])
        flash("Pausa planificada cerrada.", "success")
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=p["item_id"]) + "#pausas-plan")


@app.route("/cosesa/pausas-plan/<int:pausa_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_pausa_plan(pausa_id):
    db = get_db()
    p = db.execute("SELECT * FROM pausas_plan WHERE id = ?", (pausa_id,)).fetchone()
    if p is None:
        abort(404)
    db.execute("DELETE FROM pausas_plan WHERE id = ?", (pausa_id,))
    db.commit()
    recompute_item_horas(db, p["item_id"])
    db.close()
    flash("Pausa planificada eliminada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=p["item_id"]) + "#pausas-plan")


@app.route("/cosesa/demoras/<int:demora_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_demora(demora_id):
    db = get_db()
    demora = db.execute("SELECT * FROM demoras WHERE id = ?", (demora_id,)).fetchone()
    if demora is None:
        abort(404)
    item_id = demora["item_id"]
    db.execute("DELETE FROM demoras WHERE id = ?", (demora_id,))
    _sync_pausa(db, item_id)
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Demora eliminada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/demoras/<int:demora_id>/editar", methods=["POST"])
@cosesa_required
def editar_demora(demora_id):
    fecha_inicio = (request.form.get("fecha_inicio") or "").strip()
    fecha_fin = (request.form.get("fecha_fin") or "").strip() or None
    motivo = request.form.get("motivo", "").strip()
    db = get_db()
    demora = db.execute("SELECT * FROM demoras WHERE id = ?", (demora_id,)).fetchone()
    if demora is None:
        abort(404)
    item_id = demora["item_id"]
    if not fecha_inicio:
        flash("La demora necesita una fecha y hora de inicio.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    if fecha_fin and fecha_fin < fecha_inicio:
        flash("La fecha de fin de la demora no puede ser anterior a la de inicio.", "error")
        db.close()
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    db.execute(
        "UPDATE demoras SET fecha_inicio = ?, fecha_fin = ?, motivo = ? WHERE id = ?",
        (fecha_inicio, fecha_fin, motivo, demora_id),
    )
    _sync_pausa(db, item_id)
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Demora actualizada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/personal", methods=["POST"])
@cosesa_required
def actualizar_personal(item_id):
    db = get_db()
    item = db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    get_personal(db, item_id)  # asegura que existan las dos filas (día / noche)
    for turno, _ in TURNOS:
        valores = []
        for campo, _ in CARGOS_PERSONAL:
            try:
                v = max(0, int(request.form.get(f"{turno}_{campo}", "0") or 0))
            except ValueError:
                v = 0
            valores.append(v)
        try:
            bombas = max(0, int(request.form.get(f"{turno}_bombas", "0") or 0))
        except ValueError:
            bombas = 0
        db.execute(
            "UPDATE personal_lavado SET supervisores = ?, tecnicos_hs = ?, punteros = ?, operarios = ?, "
            "bombas = ?, actualizado_en = datetime('now') WHERE item_id = ? AND turno = ?",
            (*valores, bombas, item_id, turno),
        )
    db.commit()
    recompute_item_horas(db, item_id)
    db.close()
    flash("Personal asignado actualizado.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/observaciones", methods=["POST"])
@cosesa_required
def actualizar_observaciones(item_id):
    observaciones = request.form.get("observaciones", "").strip()
    db = get_db()
    db.execute("UPDATE items SET observaciones = ? WHERE id = ?", (observaciones, item_id))
    db.commit()
    db.close()
    flash("Observaciones actualizadas.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/foto", methods=["POST"])
@cosesa_required
def subir_foto(item_id):
    user = get_current_user()
    tipo = request.form.get("tipo", "progreso")
    comentario = request.form.get("comentario", "").strip()
    archivos = [f for f in request.files.getlist("foto") if f and f.filename]
    subidas = sum(1 for f in archivos if save_photo(item_id, f, tipo, comentario, user["id"]))
    if subidas:
        flash("Foto subida correctamente." if subidas == 1 else f"{subidas} fotos subidas correctamente.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/checklist", methods=["POST"])
@cosesa_required
def actualizar_checklist(item_id):
    db = get_db()
    item = db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    get_or_create_checklist(db, item_id)
    user = get_current_user()
    tipo_servicio = request.form.get("tipo_servicio", "").strip() or "Lavado hidrocinético industrial"
    db.execute(
        "UPDATE checklist_lavado SET tipo_servicio = ?, actualizado_en = datetime('now'), usuario_id = ? "
        "WHERE item_id = ?",
        (tipo_servicio, user["id"], item_id),
    )
    db.commit()
    db.close()
    flash("Checklist de lavado actualizado.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/checklist/puntos/nuevo", methods=["POST"])
@cosesa_required
def crear_punto_checklist(item_id):
    db = get_db()
    item = db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    etiqueta = request.form.get("etiqueta", "").strip()
    if not etiqueta:
        flash("Ingresá un nombre para el punto del checklist.", "error")
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    get_or_create_checklist(db, item_id)
    orden = db.execute(
        "SELECT COALESCE(MAX(orden), 0) + 1 FROM checklist_puntos WHERE item_id = ?", (item_id,)
    ).fetchone()[0]
    db.execute(
        "INSERT INTO checklist_puntos (item_id, orden, etiqueta) VALUES (?, ?, ?)",
        (item_id, orden, etiqueta),
    )
    db.commit()
    db.close()
    flash("Punto de checklist agregado.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/checklist/puntos/<int:punto_id>/editar", methods=["POST"])
@cosesa_required
def editar_punto_checklist(punto_id):
    db = get_db()
    punto = db.execute("SELECT * FROM checklist_puntos WHERE id = ?", (punto_id,)).fetchone()
    if punto is None:
        abort(404)
    etiqueta = request.form.get("etiqueta", "").strip() or punto["etiqueta"]
    estado = request.form.get("estado", "pendiente")
    estado = estado if estado in CHECKLIST_ESTADOS else "pendiente"
    db.execute(
        "UPDATE checklist_puntos SET etiqueta = ?, estado = ? WHERE id = ?",
        (etiqueta, estado, punto_id),
    )
    db.commit()
    item_id = punto["item_id"]
    db.close()
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/checklist/puntos/<int:punto_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_punto_checklist(punto_id):
    db = get_db()
    punto = db.execute("SELECT * FROM checklist_puntos WHERE id = ?", (punto_id,)).fetchone()
    if punto is None:
        abort(404)
    item_id = punto["item_id"]
    db.execute("DELETE FROM checklist_puntos WHERE id = ?", (punto_id,))
    db.commit()
    db.close()
    flash("Punto de checklist eliminado.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/checklist/imprimir")
@cosesa_required
def checklist_item_html(item_id):
    db = get_db()
    item = db.execute(
        "SELECT i.*, o.nombre AS obra_nombre, o.ubicacion, c.nombre AS cliente_nombre "
        "FROM items i JOIN obras o ON o.id = i.obra_id JOIN clientes c ON c.id = o.cliente_id "
        "WHERE i.id = ?", (item_id,)
    ).fetchone()
    if item is None:
        abort(404)
    checklist = get_or_create_checklist(db, item_id)
    checklist_puntos = get_checklist_puntos(db, item_id)
    piezas = db.execute(
        "SELECT * FROM piezas_lavado WHERE item_id = ? ORDER BY creado_en", (item_id,)
    ).fetchall()
    subtareas = get_subtareas(db, item_id)
    db.close()
    return render_template(
        "checklist_lavado.html", item=item, checklist=checklist, checklist_puntos=checklist_puntos,
        piezas=piezas, subtareas=subtareas, generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/cosesa/items/<int:item_id>/checklist/pdf")
@cosesa_required
def checklist_item_pdf(item_id):
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url = url_for("checklist_item_html", item_id=item_id, pdf_token=token, _external=True)
    out_path = os.path.join(tempfile.gettempdir(), f"checklist_lavado_item_{item_id}.pdf")
    render_pdf(url, out_path)
    return send_file(out_path, as_attachment=True, download_name=f"checklist_lavado_item_{item_id}.pdf")


@app.route("/cosesa/items/<int:item_id>/checklist/foto", methods=["POST"])
@cosesa_required
def subir_foto_checklist(item_id):
    user = get_current_user()
    archivos = [f for f in request.files.getlist("foto") if f and f.filename]
    subidas = sum(1 for f in archivos if save_photo(item_id, f, "certificado_lavado", "Documento firmado", user["id"], permitir_pdf=True))
    if subidas:
        flash("Documento firmado subido correctamente." if subidas == 1 else f"{subidas} archivos subidos correctamente.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/items/<int:item_id>/piezas/nueva", methods=["POST"])
@cosesa_required
def crear_pieza(item_id):
    db = get_db()
    item = db.execute("SELECT id FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        abort(404)
    nombre = request.form.get("nombre", "").strip()
    if not nombre:
        flash("Ingresá el nombre de la pieza.", "error")
        return redirect(url_for("cosesa_item_detail", item_id=item_id))
    fecha_recepcion = request.form.get("fecha_recepcion") or None
    fecha_lavado = request.form.get("fecha_lavado") or None
    precinto = request.form.get("precinto", "").strip()
    confirmado = "ok" if request.form.get("confirmado") else "pendiente"
    firmado_por_cosesa = request.form.get("firmado_por_cosesa", "").strip()
    firmado_por_cliente = request.form.get("firmado_por_cliente", "").strip()
    db.execute(
        "INSERT INTO piezas_lavado (item_id, nombre, fecha_recepcion, fecha_lavado, precinto, confirmado, "
        "firmado_por_cosesa, firmado_por_cliente) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, nombre, fecha_recepcion, fecha_lavado, precinto, confirmado,
         firmado_por_cosesa, firmado_por_cliente),
    )
    db.commit()
    db.close()
    flash("Pieza agregada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/piezas/<int:pieza_id>/editar", methods=["POST"])
@cosesa_required
def editar_pieza(pieza_id):
    db = get_db()
    pieza = db.execute("SELECT * FROM piezas_lavado WHERE id = ?", (pieza_id,)).fetchone()
    if pieza is None:
        abort(404)
    nombre = request.form.get("nombre", "").strip() or pieza["nombre"]
    fecha_recepcion = request.form.get("fecha_recepcion") or None
    fecha_lavado = request.form.get("fecha_lavado") or None
    precinto = request.form.get("precinto", "").strip()
    confirmado = "ok" if request.form.get("confirmado") else "pendiente"
    firmado_por_cosesa = request.form.get("firmado_por_cosesa", "").strip()
    firmado_por_cliente = request.form.get("firmado_por_cliente", "").strip()
    db.execute(
        "UPDATE piezas_lavado SET nombre = ?, fecha_recepcion = ?, fecha_lavado = ?, precinto = ?, "
        "confirmado = ?, firmado_por_cosesa = ?, firmado_por_cliente = ? WHERE id = ?",
        (nombre, fecha_recepcion, fecha_lavado, precinto, confirmado,
         firmado_por_cosesa, firmado_por_cliente, pieza_id),
    )
    db.commit()
    item_id = pieza["item_id"]
    db.close()
    flash("Pieza actualizada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/fotos/<int:foto_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_foto(foto_id):
    db = get_db()
    foto = db.execute("SELECT * FROM fotos WHERE id = ?", (foto_id,)).fetchone()
    if foto is None:
        db.close()
        abort(404)
    item_id = foto["item_id"]
    ruta = os.path.join(UPLOAD_DIR, foto["filename"])
    db.execute("DELETE FROM fotos WHERE id = ?", (foto_id,))
    db.commit()
    db.close()
    if os.path.isfile(ruta):
        try:
            os.remove(ruta)
        except OSError:
            pass
    flash("Archivo eliminado.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


@app.route("/cosesa/piezas/<int:pieza_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_pieza(pieza_id):
    db = get_db()
    pieza = db.execute("SELECT * FROM piezas_lavado WHERE id = ?", (pieza_id,)).fetchone()
    if pieza is None:
        abort(404)
    item_id = pieza["item_id"]
    db.execute("DELETE FROM piezas_lavado WHERE id = ?", (pieza_id,))
    db.commit()
    db.close()
    flash("Pieza eliminada.", "success")
    return redirect(url_for("cosesa_item_detail", item_id=item_id))


# ---------------------------------------------------------------------------
# Lado CLIENTE (solo lectura)
# ---------------------------------------------------------------------------

@app.route("/cliente")
@login_required("cliente")
def cliente_dashboard():
    user = get_current_user()
    db = get_db()
    obras = db.execute(
        "SELECT o.*, "
        "(SELECT COUNT(*) FROM items i WHERE i.obra_id = o.id) AS n_items, "
        "(SELECT COALESCE(AVG(CASE WHEN i.cancelada = 1 OR (i.estado = 'finalizado' AND i.avance_pct < 100) THEN NULL ELSE i.avance_pct END),0) FROM items i WHERE i.obra_id = o.id) AS avance_prom "
        "FROM obras o JOIN usuario_obras uo ON uo.obra_id = o.id "
        "WHERE uo.usuario_id = ? ORDER BY o.creado_en DESC",
        (user["id"],),
    ).fetchall()
    db.close()
    return render_template("cliente_dashboard.html", obras=obras)


def _check_obra_asignada(db, obra_id, usuario_id):
    obra = db.execute(
        "SELECT o.* FROM obras o JOIN usuario_obras uo ON uo.obra_id = o.id "
        "WHERE o.id = ? AND uo.usuario_id = ?",
        (obra_id, usuario_id),
    ).fetchone()
    if obra is None:
        abort(403)
    return obra


@app.route("/cliente/obras/<int:obra_id>")
@login_required("cliente")
def cliente_obra_detail(obra_id):
    user = get_current_user()
    db = get_db()
    obra = _check_obra_asignada(db, obra_id, user["id"])
    p = secciones_usuario(user)
    items = db.execute("SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)).fetchall()
    gantt_html, curve_html, carga_plan_html, carga_real_html = build_obra_charts(db, items)
    certificados = db.execute(
        "SELECT * FROM certificados WHERE obra_id = ? ORDER BY subida_en DESC", (obra_id,)
    ).fetchall() if "certificados" in p else []
    extra = datos_extra_obra(db, obra_id, p)
    db.close()
    return render_template(
        "cliente_obra_detail.html", obra=obra, items=items, gantt_html=gantt_html, curve_html=curve_html,
        carga_plan_html=carga_plan_html, carga_real_html=carga_real_html,
        certificados=certificados, p=p, **extra,
    )


@app.route("/cliente/items/<int:item_id>")
@login_required("cliente")
def cliente_item_detail(item_id):
    user = get_current_user()
    db = get_db()
    item = db.execute(
        "SELECT i.*, o.nombre AS obra_nombre, o.cliente_id FROM items i "
        "JOIN obras o ON o.id = i.obra_id WHERE i.id = ?", (item_id,)
    ).fetchone()
    if item is None or not usuario_puede_ver_obra(db, user, item["obra_id"]):
        abort(403)
    p = secciones_usuario(user)
    if "items" not in p:
        abort(403)
    avances = db.execute(
        "SELECT * FROM avance_log WHERE item_id = ? ORDER BY fecha DESC, id DESC", (item_id,)
    ).fetchall()
    fotos_todas = db.execute(
        "SELECT * FROM fotos WHERE item_id = ? ORDER BY subida_en DESC", (item_id,)
    ).fetchall()
    tipos_ok = set()
    if "item_antes_despues" in p:
        tipos_ok |= {"antes", "despues"}
    if "item_progreso" in p:
        tipos_ok.add("progreso")
    fotos = [f for f in fotos_todas if f["tipo"] in tipos_ok]
    fotos_checklist = [f for f in fotos_todas if f["tipo"] == "certificado_lavado"] if "item_checklist" in p else []
    checklist = db.execute("SELECT * FROM checklist_lavado WHERE item_id = ?", (item_id,)).fetchone() \
        if "item_checklist" in p else None
    checklist_puntos = get_checklist_puntos(db, item_id)
    piezas = db.execute(
        "SELECT * FROM piezas_lavado WHERE item_id = ? ORDER BY creado_en", (item_id,)
    ).fetchall()
    subtareas = get_subtareas(db, item_id) if "item_subtareas" in p else []
    db.close()
    return render_template(
        "cliente_item_detail.html", item=item, avances=avances, fotos=fotos,
        checklist=checklist, checklist_puntos=checklist_puntos,
        fotos_checklist=fotos_checklist, piezas=piezas, p=p,
        subtareas=subtareas,
    )


# ---------------------------------------------------------------------------
# Reportes
# ---------------------------------------------------------------------------

def _puede_ver_obra(db, user, obra):
    return usuario_puede_ver_obra(db, user, obra["id"])


def _secciones_reporte(user):
    """Secciones del reporte: el cliente ve solo lo que su cuenta permite;
    COSESA elige con el formulario previo (parámetros inc / elegido)."""
    if user["rol"] not in COSESA_ROLES:
        return secciones_usuario(user)
    if request.args.get("elegido"):
        return {k for k in request.args.getlist("inc") if k in SECCIONES_KEYS}
    return set(SECCIONES_DEFAULT)


@app.route("/cosesa/obras/<int:obra_id>/reporte-cliente")
@cosesa_required
def reporte_cliente_opciones(obra_id):
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    db.close()
    if obra is None:
        abort(404)
    return render_template("reporte_cliente_opciones.html", obra=obra, permisos=set(SECCIONES_DEFAULT))


@app.route("/reporte/obra/<int:obra_id>")
def reporte_obra(obra_id):
    user = get_current_user()
    if user is None:
        return redirect(url_for("login"))
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None or not _puede_ver_obra(db, user, obra):
        abort(403)
    p = _secciones_reporte(user)
    items = db.execute("SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)).fetchall()
    gantt_html, curve_html, carga_plan_html, carga_real_html = build_obra_charts(db, items)
    # Tareas a incluir: todas, o solo las finalizadas (marcadas como finalizadas
    # o con 100% de avance; las canceladas no cuentan). La curva y la carga
    # diaria siguen siendo de toda la obra.
    tareas_filtro = "finalizadas" if request.args.get("tareas") == "finalizadas" else "todas"
    items_total = len(items)
    if tareas_filtro == "finalizadas":
        items = [it for it in items
                 if not _item_cancelada(it) and (it["estado"] == "finalizado" or (it["avance_pct"] or 0) >= 100)]
        gantt_html = build_obra_charts(db, items)[0] if items else ""
    items_data = []
    for item in items:
        fotos = db.execute(
            "SELECT * FROM fotos WHERE item_id = ? ORDER BY tipo, subida_en", (item["id"],)
        ).fetchall()
        avances = db.execute(
            "SELECT * FROM avance_log WHERE item_id = ? ORDER BY fecha", (item["id"],)
        ).fetchall()
        checklist = db.execute(
            "SELECT * FROM checklist_lavado WHERE item_id = ?", (item["id"],)
        ).fetchone()
        checklist_puntos = get_checklist_puntos(db, item["id"])
        piezas = db.execute(
            "SELECT * FROM piezas_lavado WHERE item_id = ? ORDER BY creado_en", (item["id"],)
        ).fetchall()
        items_data.append({
            "item": item,
            "fotos_antes": [f for f in fotos if f["tipo"] == "antes"],
            "fotos_despues": [f for f in fotos if f["tipo"] == "despues"],
            "fotos_progreso": [f for f in fotos if f["tipo"] == "progreso"],
            "fotos_checklist": [f for f in fotos if f["tipo"] == "certificado_lavado"],
            "checklist": checklist,
            "checklist_puntos": checklist_puntos,
            "piezas": piezas,
            "avances": avances,
            "subtareas": get_subtareas(db, item["id"]) if "item_subtareas" in p else [],
        })
    certificados = db.execute(
        "SELECT * FROM certificados WHERE obra_id = ? ORDER BY subida_en DESC", (obra_id,)
    ).fetchall() if "certificados" in p else []
    extra = datos_extra_obra(db, obra_id, p)
    db.close()
    return render_template(
        "reporte_cliente.html", obra=obra, items_data=items_data,
        gantt_html=gantt_html, curve_html=curve_html, carga_plan_html=carga_plan_html,
        carga_real_html=carga_real_html,
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
        certificados=certificados, p=p, inc_list=[k for k in SECCIONES_KEYS if k in p],
        tareas_filtro=tareas_filtro, items_total=items_total, **extra,
    )


@app.route("/reporte/obra/<int:obra_id>/pdf")
def reporte_obra_pdf(obra_id):
    user = get_current_user()
    if user is None:
        return redirect(url_for("login"))
    db = get_db()
    obra = db.execute("SELECT * FROM obras WHERE id = ?", (obra_id,)).fetchone()
    puede_ver = obra is not None and _puede_ver_obra(db, user, obra)
    db.close()
    if not puede_ver:
        abort(403)
    token = make_pdf_token(user["id"])
    extra_args = {}
    if request.args.get("elegido"):
        extra_args = {"elegido": 1, "inc": request.args.getlist("inc")}
    if request.args.get("tareas") == "finalizadas":
        extra_args["tareas"] = "finalizadas"
    url = url_for("reporte_obra", obra_id=obra_id, pdf_token=token, _external=True, **extra_args)
    out_path = os.path.join(tempfile.gettempdir(), f"reporte_obra_{obra_id}.pdf")
    render_pdf(url, out_path)
    return send_file(out_path, as_attachment=True, download_name=f"reporte_obra_{obra_id}.pdf")


# ---------------------------------------------------------------------------
# Certificación de lavados hidrocinéticos (compilado de documentos firmados)
# ---------------------------------------------------------------------------

def _pdf_de_imagen(browser, img_path):
    """Convierte una imagen escaneada/foto en una página A4 PDF (bytes)."""
    import base64, mimetypes
    img_path = imagen_reducida(img_path, 2000)
    mime = mimetypes.guess_type(img_path)[0] or "image/jpeg"
    with open(img_path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()
    html = (
        "<html><head><style>@page{size:A4;margin:8mm}html,body{margin:0;padding:0}"
        ".w{width:194mm;height:281mm;display:flex;align-items:center;justify-content:center}"
        "img{max-width:100%;max-height:100%;object-fit:contain}</style></head>"
        f"<body><div class='w'><img src='data:{mime};base64,{b64}'></div></body></html>"
    )
    page = browser.new_page()
    page.set_content(html, wait_until="load")
    data = page.pdf(format="A4", print_background=True, margin={"top": "0", "bottom": "0", "left": "0", "right": "0"})
    page.close()
    return data


@app.route("/cosesa/obras/<int:obra_id>/certificacion/resumen")
@cosesa_required
def certificacion_resumen_html(obra_id):
    """Páginas de resumen que van dentro de la certificación completa:
    cronograma (barras), curva planificado vs real, demoras y horas por tarea."""
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        db.close()
        abort(404)
    items = items_obra_con_horas(db, obra_id)
    gantt_html, curve_html, _cp, _cr = build_obra_charts(db, items)
    tareas = []
    tot = {"hh": 0.0, "hm": 0.0, "trabajo": 0.0, "dia": 0.0, "noche": 0.0}
    for it in items:
        h = recompute_item_horas(db, it["id"], persistir=False) or {}
        tareas.append({
            "nombre": it["nombre"], "tag": it["tag_equipo"], "estado": it["estado"].replace("_", " "),
            "inicio": it["fecha_inicio"], "fin": it["fecha_fin"],
            "trabajo": h.get("horas_trabajo", 0), "dia": round(h.get("horas_dia", 0), 2),
            "noche": round(h.get("horas_noche", 0), 2),
            "hh": h.get("horas_hombre", 0), "hm": h.get("horas_maquina", 0),
        })
        tot["hh"] += h.get("horas_hombre", 0)
        tot["hm"] += h.get("horas_maquina", 0)
        tot["trabajo"] += h.get("horas_trabajo", 0)
        tot["dia"] += h.get("horas_dia", 0)
        tot["noche"] += h.get("horas_noche", 0)
    filas = db.execute(
        "SELECT d.*, i.nombre AS item_nombre, i.tag_equipo AS item_tag FROM demoras d "
        "JOIN items i ON i.id = d.item_id WHERE i.obra_id = ? ORDER BY d.fecha_inicio, d.id",
        (obra_id,),
    ).fetchall()
    aprendizajes = get_aprendizajes(db, obra_id)
    bitacora = get_bitacora(db, obra_id)
    fotos_equipos = []
    for it in items:
        fs = db.execute(
            "SELECT * FROM fotos WHERE item_id = ? AND tipo IN ('antes','despues') ORDER BY subida_en, id", (it["id"],)
        ).fetchall()
        if fs:
            fotos_equipos.append({
                "item": it,
                "antes": [f for f in fs if f["tipo"] == "antes"],
                "despues": [f for f in fs if f["tipo"] == "despues"],
            })
    db.close()
    demoras, dem_min = [], 0
    for d in filas:
        minutos = demora_minutos(d)
        dem_min += minutos
        demoras.append({
            "item": d["item_nombre"], "tag": d["item_tag"], "inicio": d["fecha_inicio"],
            "fin": d["fecha_fin"], "motivo": d["motivo"], "dur": fmt_duracion(minutos),
            "horas": round(minutos / 60, 2), "abierta": not d["fecha_fin"],
        })
    return render_template(
        "certificacion_resumen.html", obra=obra, gantt_html=gantt_html, curve_html=curve_html,
        tareas=tareas, tot={k: round(v, 2) for k, v in tot.items()},
        demoras=demoras, total_dem_horas=round(dem_min / 60, 2), total_dem_dur=fmt_duracion(dem_min),
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
        aprendizajes=aprendizajes, bitacora=bitacora, fotos_equipos=fotos_equipos,
    )


@app.route("/cosesa/obras/<int:obra_id>/certificacion/pdf")
@cosesa_required
def certificacion_obra_pdf(obra_id):
    import io, base64, html as _html
    from pypdf import PdfReader, PdfWriter
    from playwright.sync_api import sync_playwright

    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        db.close()
        abort(404)
    items = db.execute("SELECT * FROM items WHERE obra_id = ? ORDER BY orden, creado_en, id", (obra_id,)).fetchall()
    secciones = []  # (item, [rutas])
    for it in items:
        docs = db.execute(
            "SELECT filename FROM fotos WHERE item_id = ? AND tipo = 'certificado_lavado' ORDER BY subida_en, id",
            (it["id"],),
        ).fetchall()
        rutas = [os.path.join(UPLOAD_DIR, d["filename"]) for d in docs]
        rutas = [r for r in rutas if os.path.isfile(r)]
        if rutas:
            secciones.append((it, rutas))
    pdfs_bitacora = [
        os.path.join(UPLOAD_DIR, r["archivo"]) for r in db.execute(
            "SELECT bb.archivo FROM bitacora_bloques bb JOIN bitacora b ON b.id = bb.entrada_id "
            "WHERE b.obra_id = ? AND bb.archivo LIKE '%.pdf' ORDER BY b.fecha_hora, b.id, bb.orden, bb.id",
            (obra_id,),
        ).fetchall()
    ]
    pdfs_bitacora = [r for r in pdfs_bitacora if os.path.isfile(r)]
    db.close()
    # Resumen de la obra (cronograma, curva, demoras, horas): se genera antes de
    # abrir el Chromium del armado, porque render_pdf abre el suyo.
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url_res = url_for("certificacion_resumen_html", obra_id=obra_id, pdf_token=token, _external=True)
    res_path = os.path.join(tempfile.gettempdir(), f"certificacion_resumen_{obra_id}.pdf")
    render_pdf(url_res, res_path)
    with open(res_path, "rb") as fh:
        resumen_bytes = fh.read()
    n_resumen = len(PdfReader(io.BytesIO(resumen_bytes)).pages)

    with open(os.path.join(BASE_DIR, "static", "img", "logo.png"), "rb") as fh:
        logo_b64 = base64.b64encode(fh.read()).decode()
    esc = _html.escape

    def cover_html(indice):
        filas = "".join(
            f"<tr><td>{esc(nombre)}</td><td class='p'>{pag}</td></tr>" for nombre, pag in indice
        )
        ubic = f" · {esc(obra['ubicacion'])}" if "ubicacion" in obra.keys() and obra["ubicacion"] else ""
        return f"""<html><head><meta charset="utf-8"><style>
@page{{size:A4;margin:0}}
body{{font-family:Arial,Helvetica,sans-serif;color:#0a2540;margin:0}}
.cv{{height:297mm;box-sizing:border-box;padding:30mm 22mm 20mm;display:flex;flex-direction:column;align-items:center;text-align:center}}
.cv img{{height:42mm}}
h1{{font-size:30pt;margin:34mm 0 6mm;line-height:1.2;text-transform:uppercase;letter-spacing:1px}}
.line{{width:60mm;border-top:3px solid #0a2540;margin:0 auto 14mm}}
.meta{{font-size:15pt;line-height:1.7}}
.meta .l{{font-size:10pt;color:#667;text-transform:uppercase;letter-spacing:1px;margin-top:8px}}
.idx{{margin-top:auto;width:100%;text-align:left}}
.idx h3{{font-size:11pt;margin:0 0 4px;text-transform:uppercase;letter-spacing:1px}}
table{{width:100%;border-collapse:collapse;font-size:10pt}}
td{{padding:3px 4px;border-bottom:1px solid #dde}}
td.p{{text-align:right;width:20mm}}
.foot{{font-size:9pt;color:#667;margin-top:10mm}}
</style></head><body><div class="cv">
<img src="data:image/png;base64,{logo_b64}">
<h1>Certificación de lavados<br>hidrocinéticos</h1><div class="line"></div>
<div class="meta"><div class="l">Cliente</div>{esc(obra['cliente_nombre'])}
<div class="l">Obra</div>{esc(obra['nombre'])}{ubic}
<div class="l">Fecha de emisión</div>{datetime.now().strftime('%d/%m/%Y')}</div>
<div class="idx"><h3>Índice (página)</h3><table>{filas}</table></div>
<div class="foot">COSESA Servicios Industriales · Especialistas en Hidrocinética</div>
</div></body></html>"""

    def render_cover(browser, indice):
        page = browser.new_page()
        page.set_content(cover_html(indice), wait_until="load")
        data = page.pdf(format="A4", print_background=True, margin={"top": "0", "bottom": "0", "left": "0", "right": "0"})
        page.close()
        return data

    partes = []  # (nombre, [bytes de PDF por documento])
    with sync_playwright() as p:
        browser = p.chromium.launch(args=CHROMIUM_ARGS)
        _lista = [(it["nombre"] + (f" ({it['tag_equipo']})" if it["tag_equipo"] else ""), rutas) for it, rutas in secciones]
        if pdfs_bitacora:
            _lista.append(("Bitácora: documentos PDF adjuntos", pdfs_bitacora))
        for _nombre_sec, rutas in _lista:
            pdfs = []
            for r in rutas:
                try:
                    if r.lower().endswith(".pdf"):
                        with open(r, "rb") as fh:
                            pdfs.append(fh.read())
                    else:
                        pdfs.append(_pdf_de_imagen(browser, r))
                except Exception:
                    app.logger.exception("No se pudo incorporar %s a la certificación", r)
            if pdfs:
                partes.append((_nombre_sec, pdfs))

        # contar páginas de cada ítem para armar el índice
        paginas_item = []
        for nombre, pdfs in partes:
            n = 0
            for b in pdfs:
                try:
                    n += len(PdfReader(io.BytesIO(b)).pages)
                except Exception:
                    pass
            paginas_item.append(n)

        offset = 1
        for _ in range(2):
            pag = offset + 1
            indice = [("Resumen de la obra: cronograma, curva, horas, demoras, fotos antes/después, aprendizajes y bitácora", pag)]
            pag += n_resumen
            for (nombre, _p), n in zip(partes, paginas_item):
                indice.append((nombre, pag))
                pag += n
            cover = render_cover(browser, indice)
            n_cover = len(PdfReader(io.BytesIO(cover)).pages)
            if n_cover == offset:
                break
            offset = n_cover
        browser.close()

    writer = PdfWriter()
    for pg in PdfReader(io.BytesIO(cover)).pages:
        writer.add_page(pg)
    inicio_res = len(writer.pages)
    for pg in PdfReader(io.BytesIO(resumen_bytes)).pages:
        writer.add_page(pg)
    writer.add_outline_item("Resumen de la obra", inicio_res)
    for nombre, pdfs in partes:
        primera = True
        for b in pdfs:
            try:
                rd = PdfReader(io.BytesIO(b))
                if rd.is_encrypted:
                    rd.decrypt("")
                inicio = len(writer.pages)
                for pg in rd.pages:
                    writer.add_page(pg)
                if primera:
                    writer.add_outline_item(nombre, inicio)
                    primera = False
            except Exception:
                app.logger.exception("PDF inválido omitido en certificación")
    out_path = os.path.join(tempfile.gettempdir(), f"certificacion_lavados_obra_{obra_id}.pdf")
    with open(out_path, "wb") as fh:
        writer.write(fh)
    return send_file(out_path, as_attachment=True, download_name=f"Certificacion_lavados_hidrocineticos_obra_{obra_id}.pdf")


@app.route("/cosesa/obras/<int:obra_id>/demoras")
@cosesa_required
def reporte_demoras_obra(obra_id):
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        db.close()
        abort(404)
    filas = db.execute(
        "SELECT d.*, i.nombre AS item_nombre, i.tag_equipo AS item_tag FROM demoras d "
        "JOIN items i ON i.id = d.item_id WHERE i.obra_id = ? ORDER BY d.fecha_inicio, d.id",
        (obra_id,),
    ).fetchall()
    db.close()
    demoras = []
    por_item = {}
    total_min = 0
    for d in filas:
        minutos = demora_minutos(d)
        total_min += minutos
        clave = d["item_id"]
        if clave not in por_item:
            por_item[clave] = {"nombre": d["item_nombre"], "tag": d["item_tag"], "cantidad": 0, "min": 0}
        por_item[clave]["cantidad"] += 1
        por_item[clave]["min"] += minutos
        demoras.append({
            "item": d["item_nombre"], "tag": d["item_tag"], "inicio": d["fecha_inicio"],
            "fin": d["fecha_fin"], "motivo": d["motivo"], "dur": fmt_duracion(minutos),
            "horas": round(minutos / 60, 2), "abierta": not d["fecha_fin"],
        })
    resumen_items = sorted(por_item.values(), key=lambda x: -x["min"])
    for r in resumen_items:
        r["dur"] = fmt_duracion(r["min"])
        r["horas"] = round(r["min"] / 60, 2)
    return render_template(
        "reporte_demoras.html", obra=obra, demoras=demoras, resumen_items=resumen_items,
        total_dur=fmt_duracion(total_min), total_horas=round(total_min / 60, 2),
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/cosesa/obras/<int:obra_id>/demoras/pdf")
@cosesa_required
def reporte_demoras_obra_pdf(obra_id):
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url = url_for("reporte_demoras_obra", obra_id=obra_id, pdf_token=token, _external=True)
    out_path = os.path.join(tempfile.gettempdir(), f"reporte_demoras_{obra_id}.pdf")
    render_pdf(url, out_path)
    return send_file(out_path, as_attachment=True, download_name=f"reporte_demoras_obra_{obra_id}.pdf")


@app.route("/cosesa/reporte-interno/obra/<int:obra_id>")
@cosesa_required
def reporte_interno_obra(obra_id):
    db = get_db()
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        abort(404)
    items = items_obra_con_horas(db, obra_id)
    total_hh = sum(i["horas_hombre"] for i in items)
    total_hm = sum(i["horas_maquina"] for i in items)
    demoras_por_item = {}
    total_demoras_por_item = {}
    total_demoras_min = 0
    for i in items:
        d_item = db.execute(
            "SELECT * FROM demoras WHERE item_id = ? ORDER BY fecha_inicio", (i["id"],)
        ).fetchall()
        demoras_por_item[i["id"]] = d_item
        item_min = sum(demora_minutos(d) for d in d_item)
        total_demoras_por_item[i["id"]] = fmt_duracion(item_min)
        total_demoras_min += item_min
    gantt_html, curve_html, carga_plan_html, carga_real_html = build_obra_charts(db, items)
    db.close()
    return render_template(
        "reporte_interno.html", obra=obra, items=items, total_hh=total_hh, total_hm=total_hm,
        gantt_html=gantt_html, curve_html=curve_html,
        carga_plan_html=carga_plan_html, carga_real_html=carga_real_html,
        demoras_por_item=demoras_por_item, total_demoras_por_item=total_demoras_por_item,
        total_demoras=fmt_duracion(total_demoras_min),
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/cosesa/reporte-interno/obra/<int:obra_id>/pdf")
@cosesa_required
def reporte_interno_obra_pdf(obra_id):
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url = url_for("reporte_interno_obra", obra_id=obra_id, pdf_token=token, _external=True)
    out_path = os.path.join(tempfile.gettempdir(), f"reporte_interno_{obra_id}.pdf")
    render_pdf(url, out_path)
    return send_file(out_path, as_attachment=True, download_name=f"reporte_interno_obra_{obra_id}.pdf")


# ---------------------------------------------------------------------------
# Aprendizajes y bitácora de la obra
# ---------------------------------------------------------------------------

def _obra_o_404(db, obra_id):
    obra = db.execute(
        "SELECT o.*, c.nombre AS cliente_nombre FROM obras o JOIN clientes c ON c.id = o.cliente_id WHERE o.id = ?",
        (obra_id,),
    ).fetchone()
    if obra is None:
        db.close()
        abort(404)
    return obra


def turno_de(fecha_hora):
    """Turno según la hora: día 07:00-19:00, noche el resto."""
    d = _parse_dt(fecha_hora)
    if d is None:
        return "dia"
    return "dia" if 7 <= d.hour < 19 else "noche"


def get_aprendizajes(db, obra_id):
    return db.execute(
        "SELECT * FROM aprendizajes WHERE obra_id = ? ORDER BY COALESCE(fecha, creado_en), id", (obra_id,)
    ).fetchall()


def get_bitacora(db, obra_id, descendente=False):
    """Entradas de la bitácora con sus bloques (texto / imagen) en orden."""
    orden = "DESC" if descendente else "ASC"
    entradas = db.execute(
        f"SELECT b.*, u.nombre AS usuario_nombre FROM bitacora b LEFT JOIN usuarios u ON u.id = b.usuario_id "
        f"WHERE b.obra_id = ? ORDER BY b.fecha_hora {orden}, b.id {orden}", (obra_id,)
    ).fetchall()
    res = []
    for e in entradas:
        bloques = db.execute(
            "SELECT * FROM bitacora_bloques WHERE entrada_id = ? ORDER BY orden, id", (e["id"],)
        ).fetchall()
        res.append({"e": e, "bloques": bloques})
    return res


def _guardar_img_bitacora(obra_id, file_storage):
    if not file_storage or not file_storage.filename:
        return None
    ext = file_storage.filename.rsplit(".", 1)[-1].lower() if "." in file_storage.filename else ""
    if not (allowed_file(file_storage.filename) or ext == "pdf"):
        flash("Formato no permitido (usá imagen jpg/png/webp o un PDF).", "error")
        return None
    carpeta = os.path.join(UPLOAD_DIR, "bitacora", str(obra_id))
    os.makedirs(carpeta, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
    nombre = secure_filename(f"{ts}_{file_storage.filename}")
    file_storage.save(os.path.join(carpeta, nombre))
    return f"bitacora/{obra_id}/{nombre}"


def _borrar_archivo(rel):
    if not rel:
        return
    ruta = os.path.join(UPLOAD_DIR, rel)
    try:
        if os.path.isfile(ruta):
            os.remove(ruta)
    except OSError:
        pass


def _agregar_bloques_nuevos(db, entrada_id, obra_id, orden_inicial):
    """Lee los bloques nuevos del formulario (en el orden en que se agregaron)."""
    indices = [x for x in (request.form.get("orden", "") or "").split(",") if x.strip().isdigit()]
    orden = orden_inicial
    for i in indices:
        tipo = request.form.get(f"tipo_{i}")
        if tipo == "imagen":
            rel = _guardar_img_bitacora(obra_id, request.files.get(f"img_{i}"))
            if rel:
                db.execute(
                    "INSERT INTO bitacora_bloques (entrada_id, orden, tipo, texto, archivo) VALUES (?,?,?,?,?)",
                    (entrada_id, orden, "imagen", (request.form.get(f"pie_{i}") or "").strip(), rel),
                )
                orden += 1
        else:
            texto = (request.form.get(f"texto_{i}") or "").strip()
            if texto:
                db.execute(
                    "INSERT INTO bitacora_bloques (entrada_id, orden, tipo, texto) VALUES (?,?,?,?)",
                    (entrada_id, orden, "texto", texto),
                )
                orden += 1
    return orden


@app.route("/cosesa/obras/<int:obra_id>/aprendizajes")
@cosesa_required
def obra_aprendizajes(obra_id):
    db = get_db()
    obra = _obra_o_404(db, obra_id)
    lista = get_aprendizajes(db, obra_id)
    db.close()
    return render_template("obra_aprendizajes.html", obra=obra, aprendizajes=lista, hoy=date.today().isoformat())


@app.route("/cosesa/obras/<int:obra_id>/aprendizajes/reporte")
@cosesa_required
def reporte_aprendizajes(obra_id):
    db = get_db()
    obra = _obra_o_404(db, obra_id)
    lista = get_aprendizajes(db, obra_id)
    db.close()
    autores = sorted({(a["autor"] or "").strip() for a in lista if (a["autor"] or "").strip()})
    return render_template(
        "reporte_aprendizajes.html", obra=obra, aprendizajes=lista, autores=autores,
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/cosesa/obras/<int:obra_id>/aprendizajes/reporte/pdf")
@cosesa_required
def reporte_aprendizajes_pdf(obra_id):
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url = url_for("reporte_aprendizajes", obra_id=obra_id, pdf_token=token, _external=True)
    out_path = os.path.join(tempfile.gettempdir(), f"reporte_aprendizajes_{obra_id}.pdf")
    render_pdf(url, out_path)
    return send_file(out_path, as_attachment=True, download_name=f"aprendizajes_obra_{obra_id}.pdf")


@app.route("/cosesa/obras/<int:obra_id>/aprendizajes/nuevo", methods=["POST"])
@cosesa_required
def nuevo_aprendizaje(obra_id):
    texto = request.form.get("texto", "").strip()
    autor = request.form.get("autor", "").strip()
    fecha = request.form.get("fecha", "").strip() or date.today().isoformat()
    db = get_db()
    _obra_o_404(db, obra_id)
    if not texto:
        flash("Escribí el aprendizaje.", "error")
    else:
        db.execute(
            "INSERT INTO aprendizajes (obra_id, texto, autor, fecha, usuario_id) VALUES (?,?,?,?,?)",
            (obra_id, texto, autor, fecha, get_current_user()["id"]),
        )
        db.commit()
        flash("Aprendizaje agregado.", "success")
    db.close()
    return redirect(url_for("obra_aprendizajes", obra_id=obra_id))


@app.route("/cosesa/aprendizajes/<int:ap_id>/editar", methods=["POST"])
@cosesa_required
def editar_aprendizaje(ap_id):
    db = get_db()
    ap = db.execute("SELECT * FROM aprendizajes WHERE id = ?", (ap_id,)).fetchone()
    if ap is None:
        db.close()
        abort(404)
    texto = request.form.get("texto", "").strip()
    if not texto:
        flash("El aprendizaje no puede quedar vacío.", "error")
    else:
        db.execute(
            "UPDATE aprendizajes SET texto = ?, autor = ?, fecha = ? WHERE id = ?",
            (texto, request.form.get("autor", "").strip(), request.form.get("fecha", "").strip() or ap["fecha"], ap_id),
        )
        db.commit()
        flash("Aprendizaje actualizado.", "success")
    db.close()
    return redirect(url_for("obra_aprendizajes", obra_id=ap["obra_id"]))


@app.route("/cosesa/aprendizajes/<int:ap_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_aprendizaje(ap_id):
    db = get_db()
    ap = db.execute("SELECT * FROM aprendizajes WHERE id = ?", (ap_id,)).fetchone()
    if ap is None:
        db.close()
        abort(404)
    db.execute("DELETE FROM aprendizajes WHERE id = ?", (ap_id,))
    db.commit()
    db.close()
    flash("Aprendizaje eliminado.", "success")
    return redirect(url_for("obra_aprendizajes", obra_id=ap["obra_id"]))


@app.route("/cosesa/obras/<int:obra_id>/bitacora")
@cosesa_required
def obra_bitacora(obra_id):
    db = get_db()
    obra = _obra_o_404(db, obra_id)
    entradas = get_bitacora(db, obra_id, descendente=True)
    db.close()
    return render_template("obra_bitacora.html", obra=obra, entradas=entradas, ahora=now_local_str(), turnos=TURNOS)


@app.route("/cosesa/obras/<int:obra_id>/bitacora/nueva", methods=["POST"])
@cosesa_required
def nueva_bitacora(obra_id):
    db = get_db()
    _obra_o_404(db, obra_id)
    fecha_hora = (request.form.get("fecha_hora") or "").strip() or now_local_str()
    turno = request.form.get("turno") if request.form.get("turno") in ("dia", "noche") else turno_de(fecha_hora)
    cur = db.execute(
        "INSERT INTO bitacora (obra_id, fecha_hora, turno, usuario_id) VALUES (?,?,?,?)",
        (obra_id, fecha_hora, turno, get_current_user()["id"]),
    )
    entrada_id = cur.lastrowid
    n = _agregar_bloques_nuevos(db, entrada_id, obra_id, 0)
    if n == 0:
        db.execute("DELETE FROM bitacora WHERE id = ?", (entrada_id,))
        db.commit()
        flash("El registro estaba vacío: escribí un texto o agregá una imagen.", "error")
    else:
        db.commit()
        flash("Registro agregado a la bitácora.", "success")
    db.close()
    return redirect(url_for("obra_bitacora", obra_id=obra_id))


@app.route("/cosesa/bitacora/<int:entrada_id>/editar", methods=["GET", "POST"])
@cosesa_required
def editar_bitacora(entrada_id):
    db = get_db()
    e = db.execute("SELECT * FROM bitacora WHERE id = ?", (entrada_id,)).fetchone()
    if e is None:
        db.close()
        abort(404)
    obra_id = e["obra_id"]
    if request.method == "POST":
        fecha_hora = (request.form.get("fecha_hora") or "").strip() or e["fecha_hora"]
        turno = request.form.get("turno") if request.form.get("turno") in ("dia", "noche") else turno_de(fecha_hora)
        db.execute("UPDATE bitacora SET fecha_hora = ?, turno = ? WHERE id = ?", (fecha_hora, turno, entrada_id))
        bloques = db.execute("SELECT * FROM bitacora_bloques WHERE entrada_id = ?", (entrada_id,)).fetchall()
        for b in bloques:
            if request.form.get(f"del_{b['id']}"):
                _borrar_archivo(b["archivo"])
                db.execute("DELETE FROM bitacora_bloques WHERE id = ?", (b["id"],))
            elif b["tipo"] == "texto":
                t = (request.form.get(f"b_{b['id']}") or "").strip()
                if t:
                    db.execute("UPDATE bitacora_bloques SET texto = ? WHERE id = ?", (t, b["id"]))
                else:
                    db.execute("DELETE FROM bitacora_bloques WHERE id = ?", (b["id"],))
            else:
                db.execute("UPDATE bitacora_bloques SET texto = ? WHERE id = ?",
                           ((request.form.get(f"b_{b['id']}") or "").strip(), b["id"]))
        maxo = db.execute("SELECT COALESCE(MAX(orden), -1) FROM bitacora_bloques WHERE entrada_id = ?", (entrada_id,)).fetchone()[0]
        _agregar_bloques_nuevos(db, entrada_id, obra_id, maxo + 1)
        db.commit()
        db.close()
        flash("Registro actualizado.", "success")
        return redirect(url_for("obra_bitacora", obra_id=obra_id))
    obra = _obra_o_404(db, obra_id)
    bloques = db.execute("SELECT * FROM bitacora_bloques WHERE entrada_id = ? ORDER BY orden, id", (entrada_id,)).fetchall()
    db.close()
    return render_template("bitacora_editar.html", obra=obra, e=e, bloques=bloques, turnos=TURNOS)


@app.route("/cosesa/bitacora/<int:entrada_id>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_bitacora(entrada_id):
    db = get_db()
    e = db.execute("SELECT * FROM bitacora WHERE id = ?", (entrada_id,)).fetchone()
    if e is None:
        db.close()
        abort(404)
    for b in db.execute("SELECT archivo FROM bitacora_bloques WHERE entrada_id = ?", (entrada_id,)).fetchall():
        _borrar_archivo(b["archivo"])
    db.execute("DELETE FROM bitacora_bloques WHERE entrada_id = ?", (entrada_id,))
    db.execute("DELETE FROM bitacora WHERE id = ?", (entrada_id,))
    db.commit()
    db.close()
    flash("Registro eliminado.", "success")
    return redirect(url_for("obra_bitacora", obra_id=e["obra_id"]))


# ---------------------------------------------------------------------------
# Mantenimientos de planta (registro aparte, con reporte propio)
# ---------------------------------------------------------------------------

PRIORIDADES = (("alta", "Alta"), ("media", "Media"), ("baja", "Baja"))


def get_mantenimientos(db, obra_id):
    filas = db.execute(
        "SELECT * FROM mantenimientos WHERE obra_id = ? ORDER BY COALESCE(fecha, creado_en), id", (obra_id,)
    ).fetchall()
    res = []
    for m in filas:
        fotos = db.execute(
            "SELECT * FROM mantenimiento_fotos WHERE mantenimiento_id = ? ORDER BY id", (m["id"],)
        ).fetchall()
        res.append({"m": m, "fotos": fotos})
    return res


def _guardar_fotos_mant(db, mant_id, obra_id):
    n = 0
    for f in request.files.getlist("fotos"):
        if not f or not f.filename:
            continue
        ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
        if not (allowed_file(f.filename) or ext == "pdf"):
            flash(f"'{f.filename}': formato no permitido (usá imagen jpg/png/webp o PDF).", "error")
            continue
        carpeta = os.path.join(UPLOAD_DIR, "mantenimiento", str(obra_id))
        os.makedirs(carpeta, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        nombre = secure_filename(f"{ts}_{f.filename}")
        f.save(os.path.join(carpeta, nombre))
        db.execute(
            "INSERT INTO mantenimiento_fotos (mantenimiento_id, archivo) VALUES (?, ?)",
            (mant_id, f"mantenimiento/{obra_id}/{nombre}"),
        )
        n += 1
    return n


@app.route("/cosesa/obras/<int:obra_id>/mantenimiento")
@cosesa_required
def obra_mantenimiento(obra_id):
    db = get_db()
    obra = _obra_o_404(db, obra_id)
    lista = get_mantenimientos(db, obra_id)
    db.close()
    return render_template(
        "obra_mantenimiento.html", obra=obra, lista=lista, hoy=date.today().isoformat(),
        prioridades=PRIORIDADES,
    )


@app.route("/cosesa/obras/<int:obra_id>/mantenimiento/nuevo", methods=["POST"])
@cosesa_required
def nuevo_mantenimiento(obra_id):
    db = get_db()
    _obra_o_404(db, obra_id)
    desc = request.form.get("descripcion", "").strip()
    if not desc:
        flash("Describí el trabajo de mantenimiento.", "error")
        db.close()
        return redirect(url_for("obra_mantenimiento", obra_id=obra_id))
    estado = request.form.get("estado") if request.form.get("estado") in ("realizado", "pendiente") else "realizado"
    cur = db.execute(
        "INSERT INTO mantenimientos (obra_id, fecha, equipo, descripcion, estado, prioridad, responsable, usuario_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (obra_id, request.form.get("fecha", "").strip() or date.today().isoformat(),
         request.form.get("equipo", "").strip(), desc, estado,
         request.form.get("prioridad", "").strip(), request.form.get("responsable", "").strip(),
         get_current_user()["id"]),
    )
    _guardar_fotos_mant(db, cur.lastrowid, obra_id)
    db.commit()
    db.close()
    flash("Mantenimiento registrado.", "success")
    return redirect(url_for("obra_mantenimiento", obra_id=obra_id))


@app.route("/cosesa/mantenimientos/<int:mid>/editar", methods=["POST"])
@cosesa_required
def editar_mantenimiento(mid):
    db = get_db()
    m = db.execute("SELECT * FROM mantenimientos WHERE id = ?", (mid,)).fetchone()
    if m is None:
        db.close()
        abort(404)
    desc = request.form.get("descripcion", "").strip()
    if not desc:
        flash("La descripción no puede quedar vacía.", "error")
    else:
        estado = request.form.get("estado") if request.form.get("estado") in ("realizado", "pendiente") else m["estado"]
        db.execute(
            "UPDATE mantenimientos SET fecha = ?, equipo = ?, descripcion = ?, estado = ?, prioridad = ?, responsable = ? WHERE id = ?",
            (request.form.get("fecha", "").strip() or m["fecha"], request.form.get("equipo", "").strip(), desc, estado,
             request.form.get("prioridad", "").strip(), request.form.get("responsable", "").strip(), mid),
        )
        for f in db.execute("SELECT * FROM mantenimiento_fotos WHERE mantenimiento_id = ?", (mid,)).fetchall():
            if request.form.get(f"delfoto_{f['id']}"):
                _borrar_archivo(f["archivo"])
                db.execute("DELETE FROM mantenimiento_fotos WHERE id = ?", (f["id"],))
        _guardar_fotos_mant(db, mid, m["obra_id"])
        db.commit()
        flash("Mantenimiento actualizado.", "success")
    db.close()
    return redirect(url_for("obra_mantenimiento", obra_id=m["obra_id"]))


@app.route("/cosesa/mantenimientos/<int:mid>/realizado", methods=["POST"])
@cosesa_required
def mantenimiento_realizado(mid):
    db = get_db()
    m = db.execute("SELECT * FROM mantenimientos WHERE id = ?", (mid,)).fetchone()
    if m is None:
        db.close()
        abort(404)
    db.execute("UPDATE mantenimientos SET estado = 'realizado', fecha = ? WHERE id = ?", (date.today().isoformat(), mid))
    db.commit()
    db.close()
    flash("Marcado como realizado.", "success")
    return redirect(url_for("obra_mantenimiento", obra_id=m["obra_id"]))


@app.route("/cosesa/mantenimientos/<int:mid>/eliminar", methods=["POST"])
@cosesa_required
def eliminar_mantenimiento(mid):
    db = get_db()
    m = db.execute("SELECT * FROM mantenimientos WHERE id = ?", (mid,)).fetchone()
    if m is None:
        db.close()
        abort(404)
    for f in db.execute("SELECT archivo FROM mantenimiento_fotos WHERE mantenimiento_id = ?", (mid,)).fetchall():
        _borrar_archivo(f["archivo"])
    db.execute("DELETE FROM mantenimiento_fotos WHERE mantenimiento_id = ?", (mid,))
    db.execute("DELETE FROM mantenimientos WHERE id = ?", (mid,))
    db.commit()
    db.close()
    flash("Mantenimiento eliminado.", "success")
    return redirect(url_for("obra_mantenimiento", obra_id=m["obra_id"]))


@app.route("/cosesa/obras/<int:obra_id>/mantenimiento/reporte")
@cosesa_required
def reporte_mantenimiento(obra_id):
    db = get_db()
    obra = _obra_o_404(db, obra_id)
    lista = get_mantenimientos(db, obra_id)
    db.close()
    return render_template(
        "reporte_mantenimiento.html", obra=obra,
        realizados=[x for x in lista if x["m"]["estado"] == "realizado"],
        pendientes=[x for x in lista if x["m"]["estado"] == "pendiente"],
        generado_en=datetime.now().strftime("%d/%m/%Y %H:%M"),
    )


@app.route("/cosesa/obras/<int:obra_id>/mantenimiento/reporte/pdf")
@cosesa_required
def reporte_mantenimiento_pdf(obra_id):
    user = get_current_user()
    token = make_pdf_token(user["id"])
    url = url_for("reporte_mantenimiento", obra_id=obra_id, pdf_token=token, _external=True)
    out_path = os.path.join(tempfile.gettempdir(), f"reporte_mantenimiento_{obra_id}.pdf")
    render_pdf(url, out_path)
    # Los PDF adjuntos a cada mantenimiento se agregan completos al final.
    db = get_db()
    rutas = [
        os.path.join(UPLOAD_DIR, r["archivo"]) for r in db.execute(
            "SELECT f.archivo FROM mantenimiento_fotos f JOIN mantenimientos m ON m.id = f.mantenimiento_id "
            "WHERE m.obra_id = ? AND f.archivo LIKE '%.pdf' ORDER BY COALESCE(m.fecha, m.creado_en), m.id, f.id",
            (obra_id,),
        ).fetchall()
    ]
    db.close()
    rutas = [r for r in rutas if os.path.isfile(r)]
    if rutas:
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter()
        for pg in PdfReader(out_path).pages:
            writer.add_page(pg)
        for r in rutas:
            try:
                rd = PdfReader(r)
                if rd.is_encrypted:
                    rd.decrypt("")
                inicio = len(writer.pages)
                for pg in rd.pages:
                    writer.add_page(pg)
                writer.add_outline_item(os.path.basename(r).split("_", 1)[-1], inicio)
            except Exception:
                app.logger.exception("No se pudo agregar %s al reporte de mantenimiento", r)
        with open(out_path, "wb") as fh:
            writer.write(fh)
    return send_file(out_path, as_attachment=True, download_name=f"reporte_mantenimiento_obra_{obra_id}.pdf")


# ---------------------------------------------------------------------------
# Restaurar una copia de seguridad (.zip) subiéndola a mano — solo administrador
# ---------------------------------------------------------------------------

@app.route("/cosesa/restaurar", methods=["GET", "POST"])
@admin_required
def restaurar_backup():
    import zipfile, io, shutil
    from db import DATA_DIR
    import backup as _bk

    if request.method == "POST":
        f = request.files.get("archivo")
        if not f or not f.filename.lower().endswith(".zip"):
            flash("Subí el archivo latest.zip de la copia de seguridad.", "error")
            return redirect(url_for("restaurar_backup"))
        try:
            data = f.read()
            zf = zipfile.ZipFile(io.BytesIO(data))
            if "cosesa.db" not in zf.namelist():
                flash("Ese zip no tiene la base de datos (cosesa.db).", "error")
                return redirect(url_for("restaurar_backup"))
            tmp_dir = tempfile.mkdtemp()
            zf.extractall(tmp_dir)
            nueva_db = os.path.join(tmp_dir, "cosesa.db")
            c = sqlite3.connect(nueva_db)
            try:
                n = c.execute("SELECT COUNT(*) FROM obras").fetchone()[0]
            finally:
                c.close()
            if n == 0:
                flash("La copia no tiene ninguna obra: no se restauró para no pisar nada.", "error")
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return redirect(url_for("restaurar_backup"))
            # fotos y archivos subidos
            for root, _d, files in os.walk(tmp_dir):
                for name in files:
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, tmp_dir)
                    if rel == "cosesa.db":
                        continue
                    dest = os.path.join(DATA_DIR, rel)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copy2(full, dest)
            # base de datos (reemplazo atómico)
            os.replace(nueva_db, DB_PATH) if os.path.dirname(nueva_db) == os.path.dirname(DB_PATH) else shutil.copy2(nueva_db, DB_PATH)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            _bk._restore_fallo = False
            init_db()
            flash(f"Copia restaurada: {n} obra(s). Volvé a iniciar sesión si te lo pide.", "success")
            return redirect(url_for("index"))
        except Exception as e:
            flash(f"No se pudo restaurar: {e}", "error")
            return redirect(url_for("restaurar_backup"))
    return render_template("restaurar.html")


# ---------------------------------------------------------------------------
# Archivos subidos
# ---------------------------------------------------------------------------

_IMG_REDUCIBLES = (".jpg", ".jpeg", ".png", ".webp")
# Fuera de DATA_DIR a propósito: así el caché no entra en el backup.
_CACHE_IMG_DIR = os.path.join(tempfile.gettempdir(), "cosesa_img_cache")


def imagen_reducida(ruta_abs, ancho):
    """Devuelve la ruta de una copia JPEG de la imagen con el lado mayor <= ancho
    (girada según el EXIF del celular). Se guarda en caché. Si algo falla,
    devuelve la imagen original."""
    if not ruta_abs.lower().endswith(_IMG_REDUCIBLES) or not os.path.isfile(ruta_abs):
        return ruta_abs
    try:
        from PIL import Image, ImageOps
        st = os.stat(ruta_abs)
        clave = f"{ancho}_{int(st.st_mtime)}_{st.st_size}_" + ruta_abs.replace(os.sep, "_")[-150:]
        destino = os.path.join(_CACHE_IMG_DIR, os.path.splitext(clave)[0] + ".jpg")
        if os.path.isfile(destino):
            return destino
        os.makedirs(_CACHE_IMG_DIR, exist_ok=True)
        with Image.open(ruta_abs) as im:
            im.draft("RGB", (ancho, ancho))  # decodifica JPEG ya achicado: usa poca memoria
            im = ImageOps.exif_transpose(im)
            im.thumbnail((ancho, ancho))
            if im.mode != "RGB":
                fondo = Image.new("RGB", im.size, "white")
                fondo.paste(im, mask=im.split()[-1] if im.mode in ("RGBA", "LA") else None)
                im = fondo
            tmp = destino + ".tmp"
            im.save(tmp, "JPEG", quality=82, optimize=True)
        os.replace(tmp, destino)
        return destino
    except Exception:
        app.logger.exception("No se pudo reducir la imagen %s", ruta_abs)
        return ruta_abs


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    ancho = request.args.get("w", type=int)
    if ancho and filename.lower().endswith(_IMG_REDUCIBLES):
        ancho = max(200, min(ancho, 2400))
        ruta = os.path.realpath(os.path.join(UPLOAD_DIR, filename))
        if ruta.startswith(os.path.realpath(UPLOAD_DIR) + os.sep) and os.path.isfile(ruta):
            reducida = imagen_reducida(ruta, ancho)
            if reducida != ruta:
                return send_file(reducida, mimetype="image/jpeg", max_age=86400)
    return send_from_directory(UPLOAD_DIR, filename)


def grilla_fotos(n, ancho_mm, alto_mm, aspecto=4 / 3):
    """Reparte n fotos en filas para que ocupen el máximo posible de un recuadro.
    Devuelve una lista con la cantidad de fotos por fila (la última puede tener
    menos; sus fotos se estiran para llenar el ancho)."""
    if n <= 0:
        return []
    mejor = None
    for cols in range(1, n + 1):
        filas = -(-n // cols)
        cw, ch = ancho_mm / cols, alto_mm / filas
        # área que ocuparía una foto 4:3 entera dentro de la celda
        w = min(cw, ch * aspecto)
        puntaje = w * (w / aspecto) * n
        if mejor is None or puntaje > mejor[0]:
            mejor = (puntaje, cols, filas)
    _p, cols, filas = mejor
    # repartir parejo: p. ej. 7 fotos en 3 filas -> 3, 2, 2 (en vez de 3, 3, 1)
    base, extra = divmod(n, filas)
    return [base + (1 if i < extra else 0) for i in range(filas)]


def partir_en_filas(fotos, ancho_mm, alto_mm):
    filas, i = [], 0
    for cant in grilla_fotos(len(fotos), ancho_mm, alto_mm):
        filas.append(fotos[i:i + cant])
        i += cant
    return filas


app.jinja_env.globals["partir_en_filas"] = partir_en_filas


# Se ejecuta siempre al importar el módulo (tanto con `python3 app.py` en
# desarrollo como al arrancar con gunicorn en producción, con uno o varios
# workers). Primero intenta restaurar el último backup guardado en GitHub
# (si el backup está configurado y hay uno disponible) — así, en un hosting
# que borra el disco en cada despliegue, los datos reales sobreviven. Recién
# si no hay nada que restaurar se crea una base de datos vacía. init_db() ya
# es segura para llamar siempre: si la base ya existe no hace nada, y si
# varios workers arrancan a la vez, un lock de archivo evita que choquen.
# Módulo Preparación de obra (ex Panel de Obras COSESA): mismas obras y clientes.
import types as _types
import preparacion as _preparacion
_preparacion.init_app(app, _types.SimpleNamespace(
    get_db=get_db, get_current_user=get_current_user, cosesa_required=cosesa_required,
    admin_required=admin_required, puede=puede, obras_visibles_ids=obras_visibles_ids,
    ve_todas_las_obras=ve_todas_las_obras, is_admin=is_admin,
))

# Módulo Mantenimiento (ex "Mantenimiento, App 02")
import mantenimiento_app as _mant_app
_mant_app.init_app(app, _types.SimpleNamespace(
    get_db=get_db, get_current_user=get_current_user, cosesa_required=cosesa_required,
    puede=puede, is_admin=is_admin,
))
_mant_app.init_easytrack(app, _types.SimpleNamespace(
    get_current_user=get_current_user, cosesa_required=cosesa_required, puede=puede, is_admin=is_admin,
))

# Módulo Compras (solicitudes, órdenes de compra, recepción y gastos por centro de costos)
import compras_app as _compras_app
_compras_app.init_app(app, _types.SimpleNamespace(
    get_db=get_db, get_current_user=get_current_user, cosesa_required=cosesa_required,
    puede=puede, is_admin=is_admin,
))

# Pantalla de inicio de la Plataforma COSESA (módulos)
import plataforma as _plataforma
_plataforma.init_app(app, _types.SimpleNamespace(
    cosesa_required=cosesa_required, get_current_user=get_current_user, puede=puede,
))

restore_latest()
init_db()
iniciar_backup_periodico()
import easytrack_sync as _easytrack_sync
_easytrack_sync.iniciar_programador()   # horas y km de Easytrack todas las madrugadas
import tareas_taller_backup as _tt_backup
_tt_backup.init_app(app, _types.SimpleNamespace(admin_required=admin_required))
_tt_backup.iniciar_programador()        # copia diaria de los datos de Tareas de Taller (Firebase)
import tareas_taller_link as _tt_link
_tt_link.init_app(app, _types.SimpleNamespace(cosesa_required=cosesa_required, get_current_user=get_current_user, puede=puede))


def _bootstrap_admin():
    """Administrador de rescate definido en las variables de entorno de Render
    (ADMIN_USERNAME y ADMIN_PASSWORD). Al arrancar:
    - si ese usuario no existe, se crea como administrador;
    - si existe, se le pone esa contraseña y el rol de administrador.
    Así, si se pierde la clave, alcanza con cambiar ADMIN_PASSWORD en Render
    (Render reinicia la app sola al guardar). No hace nada si faltan las variables.
    Como varios workers pueden llegar acá a la vez, se ignora el error si otro ya
    insertó el usuario un instante antes."""
    admin_user = (os.environ.get("ADMIN_USERNAME") or "").strip()
    admin_pass = (os.environ.get("ADMIN_PASSWORD") or "").strip()
    if not (admin_user and admin_pass):
        return
    db = get_db()
    try:
        u = db.execute("SELECT * FROM usuarios WHERE username = ?", (admin_user,)).fetchone()
        if u is None:
            db.execute(
                "INSERT INTO usuarios (nombre, username, password_hash, rol) VALUES (?, ?, ?, 'cosesa_admin')",
                (os.environ.get("ADMIN_NOMBRE", "Administrador"), admin_user, generate_password_hash(admin_pass)),
            )
            print(f"[admin] Se creó el administrador '{admin_user}' desde las variables de entorno.", flush=True)
        elif not check_password_hash(u["password_hash"], admin_pass) or u["rol"] != "cosesa_admin":
            db.execute("UPDATE usuarios SET password_hash = ?, rol = 'cosesa_admin' WHERE id = ?",
                       (generate_password_hash(admin_pass), u["id"]))
            print(f"[admin] Se actualizó la contraseña de '{admin_user}' desde las variables de entorno.", flush=True)
        db.commit()
    except sqlite3.IntegrityError:
        pass
    finally:
        db.close()


_bootstrap_admin()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5050, debug=True)
