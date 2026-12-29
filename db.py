import sqlite3
import os
import fcntl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR permite apuntar la base de datos a un disco persistente montado
# aparte (por ejemplo en un hosting como Render). Si no se define, se guarda
# dentro del proyecto como hasta ahora.
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "instance"))
DB_PATH = os.path.join(DATA_DIR, "cosesa.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _column_exists(conn, table, column):
    cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    return column in cols


def _column_is_not_null(conn, table, column):
    for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if row[1] == column:
            return bool(row[3])
    return False


def _migrate_schema(conn):
    """Ajustes al esquema para bases de datos creadas con una versión anterior
    de schema.sql, sin perder los datos que ya tengan cargados. Se puede
    llamar las veces que sea: cada paso primero revisa si hace falta."""
    changed = False

    if not _column_exists(conn, "items", "pausado_en"):
        conn.execute("ALTER TABLE items ADD COLUMN pausado_en TEXT")
        changed = True

    if not _column_exists(conn, "items", "cancelada"):
        conn.execute("ALTER TABLE items ADD COLUMN cancelada INTEGER NOT NULL DEFAULT 0")
        changed = True

    if not _column_exists(conn, "usuarios", "secciones"):
        conn.execute("ALTER TABLE usuarios ADD COLUMN secciones TEXT")
        changed = True

    # Usuarios COSESA (operadores): obras visibles y permisos por acción.
    # obras_todas NULL/1 = ve todas las obras; 0 = solo las de usuario_obras.
    # permisos NULL = permisos por defecto del operador.
    if not _column_exists(conn, "usuarios", "obras_todas"):
        conn.execute("ALTER TABLE usuarios ADD COLUMN obras_todas INTEGER")
        changed = True
    if not _column_exists(conn, "usuarios", "permisos"):
        conn.execute("ALTER TABLE usuarios ADD COLUMN permisos TEXT")
        changed = True
    # 1 = el administrador le puso una contraseña nueva y tiene que cambiarla al entrar
    if not _column_exists(conn, "usuarios", "cambiar_clave"):
        conn.execute("ALTER TABLE usuarios ADD COLUMN cambiar_clave INTEGER NOT NULL DEFAULT 0")
        changed = True

    if not _column_exists(conn, "items", "orden"):
        conn.execute("ALTER TABLE items ADD COLUMN orden INTEGER NOT NULL DEFAULT 0")
        # Conserva el orden actual (por fecha de carga) dentro de cada obra.
        for (obra_id,) in conn.execute("SELECT DISTINCT obra_id FROM items").fetchall():
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM items WHERE obra_id = ? ORDER BY creado_en, id", (obra_id,)).fetchall()]
            for pos, item_id in enumerate(ids, start=1):
                conn.execute("UPDATE items SET orden = ? WHERE id = ?", (pos, item_id))
        changed = True

    if _column_is_not_null(conn, "demoras", "fecha_fin"):
        # SQLite no permite quitar un NOT NULL con ALTER TABLE: se recrea la
        # tabla con el nuevo esquema y se copian los datos existentes.
        conn.executescript(
            """
            CREATE TABLE demoras_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                fecha_inicio TEXT NOT NULL,
                fecha_fin TEXT,
                motivo TEXT,
                usuario_id INTEGER REFERENCES usuarios(id),
                creado_en TEXT DEFAULT (datetime('now'))
            );
            INSERT INTO demoras_new (id, item_id, fecha_inicio, fecha_fin, motivo, usuario_id, creado_en)
                SELECT id, item_id, fecha_inicio, fecha_fin, motivo, usuario_id, creado_en FROM demoras;
            DROP TABLE demoras;
            ALTER TABLE demoras_new RENAME TO demoras;
            """
        )
        changed = True

    # Aprendizajes de la obra y bitácora (con bloques de texto/imagen).
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS subtareas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            texto TEXT NOT NULL,
            orden INTEGER NOT NULL DEFAULT 0,
            fecha TEXT,
            creado_en TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS subtarea_puntos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subtarea_id INTEGER NOT NULL REFERENCES subtareas(id) ON DELETE CASCADE,
            etiqueta TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            orden INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS aprendizajes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obra_id INTEGER NOT NULL REFERENCES obras(id) ON DELETE CASCADE,
            texto TEXT NOT NULL,
            autor TEXT,
            fecha TEXT,
            usuario_id INTEGER REFERENCES usuarios(id),
            creado_en TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS bitacora (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obra_id INTEGER NOT NULL REFERENCES obras(id) ON DELETE CASCADE,
            fecha_hora TEXT NOT NULL,
            turno TEXT,
            usuario_id INTEGER REFERENCES usuarios(id),
            creado_en TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS mantenimientos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            obra_id INTEGER NOT NULL REFERENCES obras(id) ON DELETE CASCADE,
            fecha TEXT,
            equipo TEXT,
            descripcion TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('realizado','pendiente')),
            prioridad TEXT,
            responsable TEXT,
            usuario_id INTEGER REFERENCES usuarios(id),
            creado_en TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS mantenimiento_fotos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mantenimiento_id INTEGER NOT NULL REFERENCES mantenimientos(id) ON DELETE CASCADE,
            archivo TEXT NOT NULL,
            pie TEXT
        );
        CREATE TABLE IF NOT EXISTS bitacora_bloques (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entrada_id INTEGER NOT NULL REFERENCES bitacora(id) ON DELETE CASCADE,
            orden INTEGER NOT NULL DEFAULT 0,
            tipo TEXT NOT NULL CHECK (tipo IN ('texto','imagen')),
            texto TEXT,
            archivo TEXT
        );
        """
    )
    changed = True
    _migrate_preparacion(conn)
    import mantenimiento_app
    mantenimiento_app.migrate(conn)
    import compras_app
    compras_app.migrate(conn)

    if changed:
        conn.commit()


# Catálogo inicial de equipos (el mismo listado de la app Tareas de Taller).
# Es una sola lista para toda la plataforma: la usa Preparación de obra y la
# podrán usar los demás módulos que se sumen.
EQUIPOS_INICIALES = [
    ("Camión chasis", ["1723", "DAI", "TEC", "ATEGO"]),
    ("Compresor de aire", ["COMPRESOR"]),
    ("Dispositivo de limpieza", ["FL1", "FL2", "JEC-TEC", "POLI", "PUSHER 3 M", "PUSHER 3 R", "TWIN"]),
    ("Furgón compacto", ["B1", "B2", "B3", "K1", "K2"]),
    ("Furgón pasajeros", ["SPRINTER"]),
    ("Hidrolavadora en caliente", ["KAR1", "KAR2"]),
    ("Motobomba", ["FIAT", "GM", "H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8", "H9", "SCA"]),
    ("Sacamazo 25T / Hatz", ["SACAM1"]),
    ("Sacamazo 45T / Hatz", ["SACAM2"]),
    ("Trailer 10T", ["COM", "MAN1"]),
    ("Trailer 5T", ["MANQUE"]),
]


def equipo_id_de(nombre):
    import re
    return "eq_" + re.sub(r"[^a-z0-9]+", "_", nombre.lower()).strip("_")


def _migrate_preparacion(conn):
    """Tablas del módulo Preparación de obra. Se guardan en la misma base de
    datos que el resto de la app, así entran solas en los backups."""
    if not _column_exists(conn, "obras", "codigo"):
        # Código / número interno de la obra (ej. 413, B001).
        conn.execute("ALTER TABLE obras ADD COLUMN codigo TEXT")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pausas_plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            fecha_inicio TEXT NOT NULL,
            fecha_fin TEXT NOT NULL,
            motivo TEXT,
            usuario_id INTEGER,
            creado_en TEXT DEFAULT (datetime('now'))
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pausas_plan_item ON pausas_plan(item_id)")
    # La fecha de fin pasó a ser opcional (pausa abierta, corre hasta ahora):
    # SQLite no permite quitar el NOT NULL, así que se rehace la tabla conservando los datos.
    fin_col = [c for c in conn.execute("PRAGMA table_info(pausas_plan)").fetchall() if c[1] == "fecha_fin"]
    if fin_col and fin_col[0][3]:
        conn.execute("ALTER TABLE pausas_plan RENAME TO pausas_plan_old")
        conn.execute(
            """CREATE TABLE pausas_plan (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                fecha_inicio TEXT NOT NULL,
                fecha_fin TEXT,
                motivo TEXT,
                usuario_id INTEGER,
                creado_en TEXT DEFAULT (datetime('now'))
            )"""
        )
        conn.execute("INSERT INTO pausas_plan (id, item_id, fecha_inicio, fecha_fin, motivo, usuario_id, creado_en) "
                     "SELECT id, item_id, fecha_inicio, fecha_fin, motivo, usuario_id, creado_en FROM pausas_plan_old")
        conn.execute("DROP TABLE pausas_plan_old")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pausas_plan_item ON pausas_plan(item_id)")
    if not _column_exists(conn, "obras", "turnos"):
        # En qué turnos se trabaja la obra: ambos (24 hs), solo día (07-19) o solo noche (19-07).
        conn.execute("ALTER TABLE obras ADD COLUMN turnos TEXT NOT NULL DEFAULT 'ambos'")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS preparacion (
            obra_id INTEGER PRIMARY KEY REFERENCES obras(id) ON DELETE CASCADE,
            responsable TEXT,
            fases TEXT NOT NULL DEFAULT '[]',
            recursos TEXT NOT NULL DEFAULT '{}',
            version INTEGER NOT NULL DEFAULT 1,
            actualizado_en TEXT DEFAULT (datetime('now')),
            actualizado_por TEXT,
            creado_en TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS catalogo_equipos (
            id TEXT PRIMARY KEY,
            nombre TEXT NOT NULL,
            tipo TEXT,
            orden INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS obra_equipos (
            obra_id INTEGER NOT NULL REFERENCES obras(id) ON DELETE CASCADE,
            equipo_id TEXT NOT NULL REFERENCES catalogo_equipos(id) ON DELETE CASCADE,
            PRIMARY KEY (obra_id, equipo_id)
        );
        """
    )
    if conn.execute("SELECT COUNT(*) FROM catalogo_equipos").fetchone()[0] == 0:
        orden = 0
        for tipo, nombres in EQUIPOS_INICIALES:
            for nombre in nombres:
                orden += 1
                conn.execute(
                    "INSERT OR IGNORE INTO catalogo_equipos (id, nombre, tipo, orden) VALUES (?, ?, ?, ?)",
                    (equipo_id_de(nombre), nombre, tipo, orden),
                )
    conn.commit()


def init_db():
    """Crea la base de datos si todavía no existe, y aplica migraciones
    livianas si ya existe pero es de una versión anterior. Con gunicorn
    corriendo varios workers, más de un proceso puede llamar a esto al mismo
    tiempo en el arranque — se usa un lock de archivo para que solo uno
    escriba a la vez, y el resto no choquen entre sí."""
    os.makedirs(DATA_DIR, exist_ok=True)
    lock_path = os.path.join(DATA_DIR, ".init.lock")
    with open(lock_path, "w") as lockfile:
        fcntl.flock(lockfile, fcntl.LOCK_EX)
        try:
            need_create = not (os.path.exists(DB_PATH) and os.path.getsize(DB_PATH) > 0)
            conn = get_db()
            if need_create:
                with open(os.path.join(BASE_DIR, "schema.sql"), "r", encoding="utf-8") as f:
                    conn.executescript(f.read())
                conn.commit()
            _migrate_schema(conn)
            conn.close()
        finally:
            fcntl.flock(lockfile, fcntl.LOCK_UN)
