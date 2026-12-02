"""Generación de gráficos en SVG (sin dependencias externas):
   - Diagrama de Gantt por obra (planificado vs. barra de avance real).
   - Curva de avance planificado vs. avance real (día a día).
"""
import itertools
from datetime import datetime, date, timedelta


_DT_FORMATS = ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d")
_gantt_counter = itertools.count()


def _parse_crudo(d):
    if not d:
        return None
    for fmt in _DT_FORMATS:
        try:
            return datetime.strptime(d, fmt)
        except ValueError:
            continue
    return None


# Fechas razonables para graficar: una fecha con el año mal tipeado (0026, 2062,
# 20226…) estiraba el cronograma décadas o siglos y la página se colgaba.
ANIOS_ATRAS, ANIOS_ADELANTE = 5, 2


def fecha_razonable(dt):
    if dt is None:
        return False
    hoy = datetime.now()
    return hoy - timedelta(days=365 * ANIOS_ATRAS) <= dt <= hoy + timedelta(days=365 * ANIOS_ADELANTE)


def _parse(d):
    """Devuelve un datetime (con hora si está disponible, si no a medianoche).
    Las fechas fuera de rango (año mal cargado) se ignoran."""
    dt = _parse_crudo(d)
    return dt if fecha_razonable(dt) else None


def fechas_fuera_de_rango(items, claves=("fecha_inicio_plan", "fecha_fin_plan", "fecha_inicio", "fecha_fin")):
    """[(nombre_tarea, fecha_texto)] de fechas cargadas con un año imposible."""
    out = []
    for it in items:
        for k in claves:
            try:
                v = it[k]
            except (KeyError, IndexError):
                continue
            dt = _parse_crudo(v)
            if dt is not None and not fecha_razonable(dt):
                out.append((it["nombre"], v))
    return out


from html import escape as _esc_html


def _fmt(d):
    return d.strftime("%d/%m %H:%M")


# ---------------------------------------------------------------------------
# Turnos de trabajo de la obra: "ambos" (24 hs), "dia" (07-19) o "noche" (19-07)
# ---------------------------------------------------------------------------
TURNOS_OBRA = (("ambos", "Ambos turnos (24 hs)"), ("dia", "Solo turno día (07 a 19 hs)"), ("noche", "Solo turno noche (19 a 07 hs)"))


def norm_turnos(t):
    return t if t in ("dia", "noche") else "ambos"


def turno_de_hora(t):
    return "dia" if 7 <= t.hour < 19 else "noche"


def segmentos_turno(a, b):
    """Parte [a, b) en tramos que no cruzan las 07:00 ni las 19:00.
    Devuelve [(ini, fin, "dia"|"noche"), ...]."""
    out = []
    if not a or not b or b <= a:
        return out
    t = a
    while t < b:
        cands = []
        for h in (7, 19):
            c = t.replace(hour=h, minute=0, second=0, microsecond=0)
            if c <= t:
                c += timedelta(days=1)
            cands.append(c)
        f = min(min(cands), b)
        out.append((t, f, turno_de_hora(t)))
        t = f
    return out


def horas_dia_noche(a, b):
    """(horas de turno día, horas de turno noche) dentro de [a, b).
    Los días completos se cuentan de una (12 hs día + 12 hs noche) y solo se
    recorren los extremos, así un rango largo no traba el servidor."""
    if not a or not b or b <= a:
        return 0.0, 0.0
    d0 = a.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    d1 = b.replace(hour=0, minute=0, second=0, microsecond=0)
    if d1 <= d0:
        tramos, completos = [(a, b)], 0
    else:
        tramos, completos = [(a, d0), (d1, b)], (d1 - d0).days
    dia = noche = 12.0 * completos
    for x0, x1 in tramos:
        for i, f, tu in segmentos_turno(x0, x1):
            h = (f - i).total_seconds() / 3600
            if tu == "dia":
                dia += h
            else:
                noche += h
    return dia, noche


def horas_en_turno(a, b, turnos):
    """Horas de [a, b) que caen dentro de los turnos en que trabaja la obra."""
    turnos = norm_turnos(turnos)
    if not a or not b or b <= a:
        return 0.0
    if turnos == "ambos":
        return (b - a).total_seconds() / 3600
    dia, noche = horas_dia_noche(a, b)
    return dia if turnos == "dia" else noche


def unir_intervalos(ints):
    ints = sorted((a, b) for a, b in ints if a and b and b > a)
    out = []
    for a, b in ints:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def intervalos_pausas(pausas):
    """Filas de pausas planificadas -> [(ini, fin)] unidos."""
    ahora = datetime.now()
    # Una pausa sin fecha de fin está abierta: corre hasta ahora.
    return unir_intervalos((_parse(p["fecha_inicio"]), _parse(p["fecha_fin"]) if p["fecha_fin"] else ahora) for p in (pausas or []))


def horas_habiles(a, b, turnos, pausas_int=None):
    """Horas de [a, b) dentro del turno de la obra y fuera de las pausas planificadas."""
    h = horas_en_turno(a, b, turnos)
    for pa, pb in (pausas_int or []):
        ia, ib = max(a, pa), min(b, pb)
        if ib > ia:
            h -= horas_en_turno(ia, ib, turnos)
    return max(0.0, h)


def tramos_fuera_turno(a, b, turnos):
    """Tramos de [a, b) en que la obra NO trabaja (para sombrearlos en el gráfico)."""
    turnos = norm_turnos(turnos)
    if turnos == "ambos":
        return []
    return [(i, f) for i, f, tu in segmentos_turno(a, b) if tu != turnos]


# ---------------------------------------------------------------------------
# Diagrama de Gantt
# ---------------------------------------------------------------------------

# Reordenar filas del cronograma arrastrando (solo en la ficha de la obra para COSESA).
_GANTT_DRAG_JS = '''<script>
(function () {
  var id = "__ID__", obraId = __OBRA__, rowH = __ROWH__;
  var svgEl = document.getElementById(id + "-svg"); if (!svgEl) return;
  var msg = document.getElementById(id + "-ordenmsg");
  var rows = Array.prototype.slice.call(svgEl.querySelectorAll(".gantt-row"));
  var order = rows.slice();
  var drag = null, msgTimer = null;
  rows.forEach(function (r) { r.style.transition = "transform .15s ease"; });
  function setMsg(t, keep) {
    if (!msg) return; msg.textContent = t; clearTimeout(msgTimer);
    if (!keep) msgTimer = setTimeout(function () { msg.textContent = ""; }, 2500);
  }
  function svgY(ev) {
    var pt = svgEl.createSVGPoint(); pt.x = ev.clientX; pt.y = ev.clientY;
    return pt.matrixTransform(svgEl.getScreenCTM().inverse()).y;
  }
  function home(r) { return parseInt(r.getAttribute("data-i"), 10); }
  function place(r, pos) { r.style.transform = "translateY(" + ((pos - home(r)) * rowH) + "px)"; }
  function save() {
    var ids = order.map(function (r) { return parseInt(r.getAttribute("data-id"), 10); });
    setMsg("Guardando orden…", true);
    fetch("/cosesa/obras/" + obraId + "/orden-items", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ orden: ids })
    }).then(function (r) { return r.json().then(function (j) { return r.ok && j.ok; }); })
      .then(function (ok) { setMsg(ok ? "Orden guardado ✓" : "No se pudo guardar el orden", !ok); })
      .catch(function () { setMsg("No se pudo guardar el orden", true); });
  }
  rows.forEach(function (row) {
    var grip = row.querySelector(".gantt-grip"); if (!grip) return;
    grip.addEventListener("pointerdown", function (ev) {
      if (ev.button !== undefined && ev.button !== 0) return;
      ev.preventDefault();
      try { grip.setPointerCapture(ev.pointerId); } catch (e) {}
      var i = order.indexOf(row);
      drag = { row: row, i: i, startY: svgY(ev), target: i };
      row.style.transition = "none"; row.style.opacity = ".85";
      grip.style.cursor = "grabbing";
    });
    grip.addEventListener("pointermove", function (ev) {
      if (!drag || drag.row !== row) return;
      var dy = svgY(ev) - drag.startY;
      dy = Math.max(-drag.i * rowH, Math.min((order.length - 1 - drag.i) * rowH, dy));
      var t = Math.max(0, Math.min(order.length - 1, Math.round(drag.i + dy / rowH)));
      drag.target = t;
      row.style.transform = "translateY(" + (((drag.i - home(row)) * rowH) + dy) + "px)";
      order.forEach(function (r, p) {
        if (r === row) return;
        var np = p;
        if (drag.i < t && p > drag.i && p <= t) np = p - 1;
        else if (drag.i > t && p >= t && p < drag.i) np = p + 1;
        place(r, np);
      });
    });
    function end(ev) {
      if (!drag || drag.row !== row) return;
      var d = drag; drag = null;
      try { grip.releasePointerCapture(ev.pointerId); } catch (e) {}
      grip.style.cursor = "grab";
      row.style.opacity = ""; row.style.transition = "transform .15s ease";
      order.splice(d.i, 1); order.splice(d.target, 0, row);
      order.forEach(function (r, p) { place(r, p); });
      if (d.target !== d.i) save();
    }
    grip.addEventListener("pointerup", end);
    grip.addEventListener("pointercancel", end);
  });
})();
</script>'''


def gantt_svg(items_con_demoras, width=880, interactive=False, corte=None, turnos="ambos"):
    """Una fila por ítem. Barra clara = cronograma planificado.
    Barra azul = avance real (ancho proporcional al % de avance dentro del
    rango real transcurrido). Los segmentos rojos marcan las demoras
    registradas. Líneas punteadas verticales marcan el cambio de día.

    items_con_demoras: lista de dicts {"item": fila_item, "demoras": [filas_demora]}
    interactive: si es True (solo en la ficha de la obra para COSESA), el nombre
    del ítem es un link a su ficha y aparecen botones −/+ para ajustar el avance
    en 10 puntos sin salir de esta vista (reutiliza ajustarAvanceObra(), definido
    junto a la tabla de ítems más abajo en la misma página).
    """
    items = [d["item"] for d in items_con_demoras]
    all_dates = []
    for it in items:
        for key in ("fecha_inicio_plan", "fecha_fin_plan", "fecha_inicio", "fecha_fin"):
            d = _parse(it[key])
            if d:
                all_dates.append(d)
    # corte: en una obra finalizada, el gráfico termina en el fin del último
    # trabajo en vez de estirarse hasta hoy.
    today = corte or datetime.now()
    all_dates.append(today)

    if not all_dates:
        return "<p class='subtitle'>Todavía no hay fechas cargadas para graficar el cronograma.</p>"

    start = min(all_dates)
    end = max(all_dates)
    # La vista arranca 2 días antes del ítem que comienza primero (plan o real),
    # a las 00:00, así las barras ocupan más ancho y se leen mejor.
    inicios = []
    for it in items:
        for key in ("fecha_inicio_plan", "fecha_inicio"):
            d = _parse(it[key])
            if d:
                inicios.append(d)
    if inicios:
        start = min(inicios).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    if start >= end:
        end = start + timedelta(days=7)
    total_span = (end - start).total_seconds() or 1

    label_w = 260 if interactive else 230
    chart_x0 = label_w + 10
    chart_w = width - chart_x0 - 20
    row_h = 38
    top_pad = 76
    height = top_pad + row_h * len(items) + 20

    def x(d):
        return chart_x0 + (d - start).total_seconds() / total_span * chart_w

    pd = chart_w / (total_span / 86400.0)  # unidades del viewBox por día

    chart_id = f"gantt-{next(_gantt_counter)}"
    turnos = norm_turnos(turnos)
    svg = [f'<svg id="{chart_id}-svg" viewBox="0 0 {width} {height}" width="100%" style="font-family:inherit;">']
    patron = f"{chart_id}-fuera"
    svg.append(
        f'<defs><pattern id="{patron}" patternUnits="userSpaceOnUse" width="6" height="6" patternTransform="rotate(45)">'
        f'<rect width="6" height="6" fill="#dfe3e8" fill-opacity=".85"/><line x1="0" y1="0" x2="0" y2="6" stroke="#9aa4ae" stroke-width="2"/></pattern>'
        f'<pattern id="{chart_id}-pausa" patternUnits="userSpaceOnUse" width="7" height="7" patternTransform="rotate(-45)">'
        f'<rect width="7" height="7" fill="#d9ecf7"/><line x1="0" y1="0" x2="0" y2="7" stroke="#3d8fc4" stroke-width="2.4"/></pattern></defs>'
    )
    hay_pausas = any(d.get("pausas") for d in items_con_demoras)

    def pausas_plan(d, a, b, y0, h):
        """Pausas planificadas (cambio de frente, etc.) rayadas en celeste."""
        for p in d.get("pausas") or []:
            abierta = not p["fecha_fin"]
            pa, pb = _parse(p["fecha_inicio"]), (_parse(p["fecha_fin"]) if not abierta else datetime.now())
            if not pa or not pb or pb <= pa:
                continue
            ia, ib = max(pa, a), min(pb, b)
            if ib <= ia:
                continue
            fx0, fx1 = x(ia), x(ib)
            if fx1 - fx0 > 0.2:
                borde = ' stroke-dasharray="3,2" stroke-width="1.5"' if abierta else ' stroke-width=".8"'
                svg.append(f'<rect x="{fx0:.1f}" y="{y0}" width="{fx1 - fx0:.1f}" height="{h}" fill="url(#{chart_id}-pausa)" stroke="#2f7fb3"{borde}>'
                           f'<title>Pausa planificada: {_fmt(pa)} a {"ahora (abierta)" if abierta else _fmt(pb)}{(" · " + _esc_html(str(p["motivo"]))) if p["motivo"] else ""}</title></rect>')

    def fuera_turno(a, b, y0, h):
        """Sombrea con rayado los tramos de [a, b) fuera del turno de la obra."""
        a, b = max(a, start), min(b, end)
        if b <= a:
            return
        for fi, ff in tramos_fuera_turno(a, b, turnos):
            fx0, fx1 = x(fi), x(ff)
            if fx1 - fx0 > 0.2:
                svg.append(f'<rect x="{fx0:.1f}" y="{y0}" width="{fx1 - fx0:.1f}" height="{h}" fill="url(#{patron})"/>')

    # Franjas de turno de fondo: turno día 07:00-19:00 (blanco) y turno noche
    # 19:00-07:00 del día siguiente (gris azulado), para todo el rango visible.
    banda_cursor = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while banda_cursor <= end:
        dia_ini = banda_cursor.replace(hour=7, minute=0)
        dia_fin = banda_cursor.replace(hour=19, minute=0)
        noche_ini = dia_fin
        noche_fin = dia_ini + timedelta(days=1)
        dx0, dx1 = x(max(dia_ini, start)), x(min(dia_fin, end))
        if dx1 > dx0:
            fill_d = "#fffdf5" if turnos != "noche" else "#e4e7eb"
            svg.append(f'<rect x="{dx0:.1f}" y="{top_pad - 4}" width="{dx1 - dx0:.1f}" height="{height - top_pad - 6:.1f}" fill="{fill_d}"/>')
        nx0, nx1 = x(max(noche_ini, start)), x(min(noche_fin, end))
        if nx1 > nx0:
            fill_n = "#eef1f6" if turnos != "dia" else "#e4e7eb"
            svg.append(f'<rect x="{nx0:.1f}" y="{top_pad - 4}" width="{nx1 - nx0:.1f}" height="{height - top_pad - 6:.1f}" fill="{fill_n}"/>')
        banda_cursor += timedelta(days=1)

    # Cabecera del gráfico en 4 filas bien separadas (así no se pisan los
    # textos al hacer zoom, que agranda todo proporcionalmente):
    #   fila 1 (arriba de todo): rango general de fechas, en los dos extremos.
    #   fila 2: marcas de hora cada 6hs (solo el número, sin "h").
    #   fila 3: línea de "hoy".
    #   fila 4 (pegada al gráfico): fecha de cada cambio de día.
    y_rango = 14
    y_horas = 32
    y_hoy = 50
    y_dia = top_pad - 10

    # Marcas de hora cada 6hs (00/06/12/18), finitas — dan la resolución
    # horaria; se ven mejor haciendo zoom con los botones de abajo.
    hora_cursor = start.replace(minute=0, second=0, microsecond=0)
    while hora_cursor <= end:
        if hora_cursor.hour % 6 == 0:
            hx = x(hora_cursor)
            es_cambio_de_dia = hora_cursor.hour == 0
            if not es_cambio_de_dia:
                svg.append(f'<line class="gt" x1="{hx:.1f}" y1="{top_pad - 2}" x2="{hx:.1f}" y2="{top_pad + 2}" stroke="#c7d0d6" stroke-width="1"/>')
                svg.append(f'<text class="gh" x="{hx:.1f}" y="{y_horas}" font-size="8" fill="#9aa4ab" text-anchor="middle">{hora_cursor.strftime("%H")}</text>')
        hora_cursor += timedelta(hours=1)

    # líneas punteadas verticales para cada cambio de día + etiqueta de fecha
    day = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    dia_idx = 1
    while day < end:
        dx = x(day)
        svg.append(f'<line x1="{dx:.1f}" y1="{top_pad - 4}" x2="{dx:.1f}" y2="{height - 10}" stroke="#d5dade" stroke-width="1" stroke-dasharray="3,3" />')
        svg.append(f'<text class="gd" data-i="{dia_idx}" x="{dx:.1f}" y="{y_dia}" font-size="10" font-weight="600" fill="#6b7580" text-anchor="middle">{day.strftime("%d/%m")}</text>')
        day += timedelta(days=1)
        dia_idx += 1

    # eje de fechas arriba (rango general, en los extremos)
    svg.append(f'<text x="{chart_x0}" y="{y_rango}" font-size="11" fill="#6b7580">{_fmt(start)}</text>')
    svg.append(f'<text x="{chart_x0 + chart_w}" y="{y_rango}" font-size="11" fill="#6b7580" text-anchor="end">{_fmt(end)}</text>')
    # línea de "hoy"
    today_x = x(today)
    svg.append(f'<line x1="{today_x:.1f}" y1="{top_pad - 6}" x2="{today_x:.1f}" y2="{height - 10}" stroke="#c0392b" stroke-width="1.5" stroke-dasharray="4,3" />')
    texto_hoy = "fin obra" if corte else "hoy"
    svg.append(f'<text x="{today_x:.1f}" y="{y_hoy}" font-size="10" font-weight="600" fill="#c0392b" text-anchor="middle">{texto_hoy}</text>')

    y = top_pad
    for fila_idx, d in enumerate(items_con_demoras):
        it = d["item"]
        # Cada fila (nombre, botones, barras, % de avance) va dentro de su propio
        # grupo <g>, así se puede arrastrar completa para reordenarla.
        svg.append(f'<g class="gantt-row" data-id="{it["id"]}" data-i="{fila_idx}">')
        nombre = it["nombre"]
        try:
            if it["cancelada"]:
                nombre = nombre + " [CANCELADA]"
        except (KeyError, IndexError):
            pass
        tag = (it["tag_equipo"] or "").strip() if "tag_equipo" in it.keys() else ""
        plan_ini, plan_fin = _parse(it["fecha_inicio_plan"]), _parse(it["fecha_fin_plan"])
        real_ini, real_fin = _parse(it["fecha_inicio"]), _parse(it["fecha_fin"]) or today
        avance = it["avance_pct"]

        max_chars = 34 if not interactive else 26
        nombre_corto = nombre[:max_chars]
        tag_corto = tag[:max_chars]
        # Con TAG: línea de arriba en negrita con el nombre de la tarea, línea de
        # abajo más chica con el TAG en gris.
        # Sin TAG: una sola línea centrada con el nombre, como antes.
        tag_y = y + row_h / 2 - 5
        nombre_y = y + row_h / 2 + 9
        sola_y = y + row_h / 2 + 4
        if interactive:
            if tag_corto:
                svg.append(
                    f'<a href="/cosesa/items/{it["id"]}">'
                    f'<text x="0" y="{tag_y:.1f}" font-size="12" font-weight="700" fill="#33456b" '
                    f'text-decoration="underline" style="cursor:pointer;">{nombre_corto}</text>'
                    f'<text x="0" y="{nombre_y:.1f}" font-size="10" fill="#7a848c" '
                    f'style="cursor:pointer;">{tag_corto}</text>'
                    f'</a>'
                )
            else:
                svg.append(
                    f'<a href="/cosesa/items/{it["id"]}"><text x="0" y="{sola_y:.1f}" '
                    f'font-size="12" fill="#23272b" text-decoration="underline" style="cursor:pointer;">'
                    f'{nombre_corto}</text></a>'
                )
            btn_y = y + row_h / 2
            # Manija para arrastrar la fila (6 puntitos) + zona de agarre.
            svg.append(
                f'<g class="gantt-grip" style="cursor:grab;touch-action:none;">'
                f'<title>Arrastrá para reordenar esta fila</title>'
                f'<rect x="243" y="{y + 3:.1f}" width="24" height="{row_h - 6}" rx="4" fill="transparent"/>'
                + ''.join(
                    f'<circle cx="{gx}" cy="{btn_y + gy:.1f}" r="1.6" fill="#8a949c"/>'
                    for gx in (251, 259) for gy in (-6, 0, 6)
                )
                + '</g>'
            )
            svg.append(
                f'<g style="cursor:pointer;" onclick="ajustarAvanceObra({it["id"]}, -10)">'
                f'<circle cx="205" cy="{btn_y:.1f}" r="10" fill="#eef2f5" stroke="#c7d0d6"/>'
                f'<text x="205" y="{btn_y + 4:.1f}" font-size="13" fill="#33456b" text-anchor="middle">-</text>'
                f'</g>'
            )
            svg.append(
                f'<g style="cursor:pointer;" onclick="ajustarAvanceObra({it["id"]}, 10)">'
                f'<circle cx="230" cy="{btn_y:.1f}" r="10" fill="#eef2f5" stroke="#c7d0d6"/>'
                f'<text x="230" y="{btn_y + 4:.1f}" font-size="13" fill="#33456b" text-anchor="middle">+</text>'
                f'</g>'
            )
        else:
            if tag_corto:
                svg.append(f'<text x="0" y="{tag_y:.1f}" font-size="12" font-weight="700" fill="#33456b">{nombre_corto}</text>')
                svg.append(f'<text x="0" y="{nombre_y:.1f}" font-size="10" fill="#7a848c">{tag_corto}</text>')
            else:
                svg.append(f'<text x="0" y="{sola_y:.1f}" font-size="12" fill="#23272b">{nombre_corto}</text>')

        bar_y = y + 6
        bar_h = row_h - 16

        if plan_ini and plan_fin:
            px0, px1 = x(plan_ini), x(plan_fin)
            # Barra planificada bien visible (dorado COSESA). Más abajo se
            # vuelve a dibujar su contorno punteado ENCIMA de la barra real,
            # para ver dónde estaba programado el lavado aunque se superpongan.
            svg.append(f'<rect x="{px0:.1f}" y="{bar_y}" width="{max(px1-px0,2):.1f}" height="{bar_h}" rx="4" fill="#f7dc8e" stroke="#c99a1f" stroke-width="1.5"/>')
            fuera_turno(plan_ini, plan_fin, bar_y, bar_h)
            pausas_plan(d, plan_ini, plan_fin, bar_y, bar_h)

        if real_ini:
            rx0, rx1 = x(real_ini), x(real_fin)
            full_w = max(rx1 - rx0, 2)
            svg.append(f'<rect x="{rx0:.1f}" y="{bar_y}" width="{full_w:.1f}" height="{bar_h}" rx="4" fill="#e6eaf1" stroke="#33456b" stroke-width="1"/>')
            fill_w = full_w * (avance / 100)
            svg.append(f'<rect x="{rx0:.1f}" y="{bar_y}" width="{fill_w:.1f}" height="{bar_h}" rx="4" fill="#33456b"/>')
            fuera_turno(real_ini, real_fin, bar_y, bar_h)
            pausas_plan(d, real_ini, real_fin, bar_y, bar_h)

            # demoras en rojo, superpuestas sobre la barra de avance real. Una
            # demora sin fecha_fin es una pausa todavía abierta: se dibuja
            # hasta "hoy" con un borde punteado para diferenciarla de una
            # demora ya cerrada.
            for dem in d["demoras"]:
                dini = _parse(dem["fecha_inicio"])
                abierta = not dem["fecha_fin"]
                dfin = _parse(dem["fecha_fin"]) if not abierta else today
                if not dini or not dfin or dfin <= dini:
                    continue
                ddx0, ddx1 = max(x(dini), rx0), min(x(dfin), rx1)
                if ddx1 <= ddx0:
                    continue
                borde = ' stroke="#7a1f14" stroke-width="1.5" stroke-dasharray="3,2"' if abierta else ''
                svg.append(f'<rect x="{ddx0:.1f}" y="{bar_y}" width="{(ddx1-ddx0):.1f}" height="{bar_h}" fill="#c0392b"{borde}/>')

            # contorno punteado de lo planificado, por encima de la barra real
            if plan_ini and plan_fin:
                svg.append(f'<rect x="{px0:.1f}" y="{bar_y}" width="{max(px1-px0,2):.1f}" height="{bar_h}" rx="4" fill="none" stroke="#8a6508" stroke-width="1.6" stroke-dasharray="5,3"/>')

            etiqueta_avance = f'{avance}%' + (' ⏸ pausado' if it["pausado_en"] else '')
            svg.append(f'<text x="{rx1 + 6:.1f}" y="{y + row_h/2 + 4}" font-size="11" fill="#33456b" font-weight="600">{etiqueta_avance}</text>')
        else:
            svg.append(f'<text x="{chart_x0}" y="{y + row_h/2 + 4}" font-size="11" fill="#9aa4ab">Pendiente de inicio</text>')

        svg.append('</g>')
        y += row_h

    svg.append('</svg>')
    legend = (
        '<div style="display:flex;gap:18px;font-size:12px;color:#6b7580;margin-top:6px;flex-wrap:wrap;">'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#f7dc8e;border:1.5px solid #c99a1f;border-radius:3px;vertical-align:middle;"></span> Planificado</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border:1.6px dashed #8a6508;border-radius:3px;vertical-align:middle;"></span> Contorno planificado (sobre el avance real)</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#33456b;border-radius:3px;vertical-align:middle;"></span> Avance real</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#c0392b;border-radius:3px;vertical-align:middle;"></span> Demora</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#c0392b;border:1.5px dashed #7a1f14;border-radius:3px;vertical-align:middle;"></span> Pausa en curso</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border:1px dashed #c0392b;border-radius:3px;vertical-align:middle;"></span> Hoy</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;border:1px dashed #d5dade;border-radius:3px;vertical-align:middle;"></span> Cambio de día</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#fffdf5;border:1px solid #e5decf;border-radius:3px;vertical-align:middle;"></span> Turno día (07-19h)</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#eef1f6;border:1px solid #ced6e0;border-radius:3px;vertical-align:middle;"></span> Turno noche (19-07h)</span>'
        + ('<span><span style="display:inline-block;width:12px;height:12px;background:repeating-linear-gradient(45deg,#9aa4ae 0 2px,#dfe3e8 2px 6px);border-radius:3px;vertical-align:middle;"></span> '
           f'Fuera de turno (la obra trabaja {"solo de día" if turnos == "dia" else "solo de noche"}: esas horas no cuentan)</span>' if turnos != "ambos" else '')
        + ('<span><span style="display:inline-block;width:12px;height:12px;background:repeating-linear-gradient(-45deg,#3d8fc4 0 2px,#d9ecf7 2px 7px);border-radius:3px;vertical-align:middle;"></span> '
           'Pausa planificada (cambio de frente, etc.: no cuenta como trabajo ni como demora)</span>' if hay_pausas else '')
        + '</div>'
    )
    raras = fechas_fuera_de_rango(items)
    aviso = (
        '<div class="flash flash-error" style="margin-bottom:10px;">⚠ Hay fechas con el año mal cargado, que no se dibujan en el cronograma ni en las curvas. Corregilas en la tarea: '
        + "; ".join(f"<b>{_esc_html(str(n))}</b> ({_esc_html(str(v)).replace('T', ' ')})" for n, v in raras[:10])
        + ('…' if len(raras) > 10 else '') + '</div>'
    ) if raras else ''
    toolbar = aviso + (
        f'<div class="no-print" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;">'
        f'<span class="subtitle" style="margin:0;">Zoom del cronograma:</span>'
        f'<button type="button" class="btn btn-sm btn-outline" onclick="gnttZoom(\'{chart_id}\', -1)">−</button>'
        f'<span class="subtitle" id="{chart_id}-zoomlabel" style="margin:0;min-width:40px;text-align:center;display:inline-block;">100%</span>'
        f'<button type="button" class="btn btn-sm btn-outline" onclick="gnttZoom(\'{chart_id}\', 1)">+</button>'
        f'<button type="button" class="btn btn-sm btn-outline" onclick="gnttZoom(\'{chart_id}\', 0)">Restablecer</button>'
        f'<span class="subtitle" style="margin:0;">(o hacé scroll horizontal una vez que hagas zoom)</span>'
        + (
            f'<span class="subtitle" style="margin:0 0 0 auto;">Arrastrá la manija ⋮⋮ de cada fila para reordenarla '
            f'<b id="{chart_id}-ordenmsg" style="margin-left:6px;"></b></span>'
            if interactive else ''
        )
        + f'</div>'
        f'<div style="overflow-x:auto;">{"".join(svg)}</div>'
        f'<script>'
        f'(function(){{'
        f'if (!window.__gnttZoomState) window.__gnttZoomState = {{}};'
        f'window.__gnttZoomState["{chart_id}"] = {{ factor: 1, vbw: {width}, pd: {pd:.4f} }};'
        f'window.gnttApply = window.gnttApply || function (id) {{'
        f'var st = window.__gnttZoomState[id]; if (!st) return;'
        f'var svgEl = document.getElementById(id + "-svg"); if (!svgEl) return;'
        f'var cw = svgEl.parentNode.clientWidth || st.vbw;'
        f'if (st.factor === 1) {{ svgEl.style.width = "100%"; }} else {{ svgEl.style.width = (cw * st.factor) + "px"; svgEl.style.maxWidth = "none"; }}'
        f'var s = (svgEl.getBoundingClientRect().width || cw) / st.vbw;'
        f'var pxDay = st.pd * s;'
        f'var k = 1; while (pxDay * k < 46 && k < 64) k *= 2;'
        f'var showH = (pxDay / 4) >= 19;'
        f'var showT = (pxDay / 4) >= 8;'
        f'svgEl.querySelectorAll(".gd").forEach(function (e) {{ e.setAttribute("font-size", (11 / s).toFixed(2)); e.style.display = (parseInt(e.getAttribute("data-i"), 10) % k === 0) ? "" : "none"; }});'
        f'svgEl.querySelectorAll(".gh").forEach(function (e) {{ e.setAttribute("font-size", (9 / s).toFixed(2)); e.style.display = showH ? "" : "none"; }});'
        f'svgEl.querySelectorAll(".gt").forEach(function (e) {{ e.style.display = showT ? "" : "none"; }});'
        f'}};'
        f'window.gnttZoom = window.gnttZoom || function (id, dir) {{'
        f'var st = window.__gnttZoomState[id]; if (!st) return;'
        f'if (dir === 0) {{ st.factor = 1; }} else {{ st.factor = Math.max(1, Math.min(6, st.factor + dir * 0.5)); }}'
        f'window.gnttApply(id);'
        f'var label = document.getElementById(id + "-zoomlabel");'
        f'if (label) label.textContent = Math.round(st.factor * 100) + "%";'
        f'}};'
        f'window.gnttApply("{chart_id}");'
        f'window.addEventListener("resize", function () {{ window.gnttApply("{chart_id}"); }});'
        f'}})();'
        f'</script>'
    )
    if interactive and items:
        toolbar += _GANTT_DRAG_JS.replace("__ID__", chart_id).replace("__OBRA__", str(int(items[0]["obra_id"]))).replace("__ROWH__", str(row_h))
    return toolbar + legend


# ---------------------------------------------------------------------------
# Curva de avance: planificado (lineal) vs. real (según bitácora)
# ---------------------------------------------------------------------------

def _expected_pct(day, plan_ini, plan_fin, turnos="ambos", pausas_int=None):
    if not (plan_ini and plan_fin) or plan_fin <= plan_ini:
        return None
    if day <= plan_ini:
        return 0.0
    if day >= plan_fin:
        return 100.0
    if norm_turnos(turnos) != "ambos" or pausas_int:
        total = horas_habiles(plan_ini, plan_fin, turnos, pausas_int)
        if total > 0:
            return horas_habiles(plan_ini, day, turnos, pausas_int) / total * 100
    return (day - plan_ini).total_seconds() / (plan_fin - plan_ini).total_seconds() * 100


def _actual_pct_series(item_avances, day):
    """Último % conocido en o antes de `day` según la bitácora (carry-forward)."""
    val = 0.0
    for a in item_avances:
        fecha = _parse(a["fecha"])
        if fecha and fecha <= day:
            val = a["avance_pct"]
    return val


def _real_pct(d, day, hoy, turnos="ambos"):
    """Avance real de una tarea en `day` según sus fechas REALES de ejecución
    (inicio real -> fin real, o -> hoy si sigue en curso), repartido en las horas
    de trabajo de la obra. Así la curva coincide con las barras reales del
    cronograma, aunque el avance se haya cargado días después.
    Si la tarea tiene avance pero no tiene inicio real, se usa la bitácora."""
    it = d["item"]
    pct_final = float(it["avance_pct"] or 0)
    ini = _parse(it["fecha_inicio"])
    if not ini:
        return _actual_pct_series(d["avances"], day)
    if day <= ini:
        return 0.0
    fin = _parse(it["fecha_fin"]) if it["estado"] == "finalizado" else None
    if it["estado"] == "finalizado" and not fin:
        ult = [f for f in (_parse(a["fecha"]) for a in d["avances"]) if f]
        fin = max(ult) if ult else hoy
    fin = fin or hoy
    if fin <= ini or day >= fin:
        return pct_final
    total = horas_habiles(ini, fin, turnos, d.get("pausas_int"))
    if total > 0:
        return pct_final * horas_habiles(ini, day, turnos, d.get("pausas_int")) / total
    return pct_final * (day - ini).total_seconds() / (fin - ini).total_seconds()


def curve_svg(items_con_avances, width=880, corte=None, turnos="ambos"):
    """items_con_avances: lista de dicts {item: row, avances: [rows...]}"""
    all_dates = []
    for d in items_con_avances:
        it = d["item"]
        for key in ("fecha_inicio_plan", "fecha_fin_plan", "fecha_inicio", "fecha_fin"):
            dt = _parse(it[key])
            if dt:
                all_dates.append(dt)
        if not _parse(it["fecha_inicio"]):      # sin fechas reales se usa la bitácora
            for a in d["avances"]:
                dt = _parse(a["fecha"])
                if dt:
                    all_dates.append(dt)
    today = corte or datetime.now()
    all_dates.append(today)
    if not all_dates:
        return "<p class='subtitle'>Cargá fechas de inicio/fin planificadas para poder comparar el avance.</p>"

    start = min(all_dates)
    end = max(all_dates)
    if start == end:
        end = start + timedelta(days=7)
    total_days = (end - start).days
    step = max(1, total_days // 60)  # limitar cantidad de puntos
    days = [start + timedelta(days=i) for i in range(0, total_days + 1, step)]
    if days[-1] != end:
        days.append(end)

    expected_points = []
    actual_points = []
    for day in days:
        exp_vals = []
        act_vals = []
        for d in items_con_avances:
            it = d["item"]
            plan_ini, plan_fin = _parse(it["fecha_inicio_plan"]), _parse(it["fecha_fin_plan"])
            exp = _expected_pct(day, plan_ini, plan_fin, turnos, d.get("pausas_int"))
            if exp is not None:
                exp_vals.append(exp)
            act_vals.append(_real_pct(d, day, today, turnos))
        expected_points.append(sum(exp_vals) / len(exp_vals) if exp_vals else None)
        actual_points.append(sum(act_vals) / len(act_vals) if act_vals else 0)

    if all(v is None for v in expected_points):
        return "<p class='subtitle'>Todavía no cargaste fechas de inicio/fin planificadas para los ítems: no se puede trazar el cronograma comparativo.</p>"

    chart_x0, chart_x1 = 50, width - 20
    chart_y0, chart_y1 = 44, 244
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0
    span = (end - start).total_seconds() or 1

    def xt(dt):
        return chart_x0 + ((dt - start).total_seconds() / span) * chart_w

    def x(i):
        return xt(days[i])

    def y(v):
        return chart_y1 - (v / 100) * chart_h

    svg = [f'<svg viewBox="0 0 {width} {chart_y1 + 40}" width="100%" style="font-family:inherit;">']
    # grilla horizontal 0/25/50/75/100
    for pct in (0, 25, 50, 75, 100):
        gy = y(pct)
        svg.append(f'<line x1="{chart_x0}" y1="{gy:.1f}" x2="{chart_x1}" y2="{gy:.1f}" stroke="#eceff1" stroke-width="1"/>')
        svg.append(f'<text x="{chart_x0-8}" y="{gy+3:.1f}" font-size="10" fill="#6b7580" text-anchor="end">{pct}%</text>')

    # línea planificada (punteada)
    pts = [(x(i), y(v)) for i, v in enumerate(expected_points) if v is not None]
    if len(pts) > 1:
        path = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts)
        svg.append(f'<polyline points="{path}" fill="none" stroke="#9aa4ab" stroke-width="2" stroke-dasharray="6,4"/>')

    # línea real (sólida, azul)
    pts2 = [(x(i), y(v)) for i, v in enumerate(actual_points) if days[i] <= today]
    if not pts2 or pts2[-1][0] < xt(today) - 0.5:
        pts2.append((xt(today), y(sum(_real_pct(d, today, today, turnos) for d in items_con_avances) / max(1, len(items_con_avances)))))
    path2 = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts2)
    svg.append(f'<polyline points="{path2}" fill="none" stroke="#33456b" stroke-width="2.5"/>')

    # líneas verticales: inicio de obra, fin de obra y día en curso
    plan_ini_all = [_parse(d["item"]["fecha_inicio_plan"]) for d in items_con_avances]
    plan_fin_all = [_parse(d["item"]["fecha_fin_plan"]) for d in items_con_avances]
    plan_ini_all = [v for v in plan_ini_all if v]
    plan_fin_all = [v for v in plan_fin_all if v]
    if not plan_ini_all:
        plan_ini_all = [v for v in (_parse(d["item"]["fecha_inicio"]) for d in items_con_avances) if v]
    obra_ini = min(plan_ini_all) if plan_ini_all else None
    obra_fin = max(plan_fin_all) if plan_fin_all else None
    pct_hoy = (sum(_real_pct(d, today, today, turnos) for d in items_con_avances)
               / len(items_con_avances)) if items_con_avances else 0

    def anchor(px):
        if px < chart_x0 + 70:
            return "start"
        if px > chart_x1 - 70:
            return "end"
        return "middle"

    marcas = []
    if obra_ini:
        marcas.append((obra_ini, "#2e7d4f", f"Inicio {obra_ini.strftime('%d/%m')}", 14, "5,4"))
    if obra_fin:
        marcas.append((obra_fin, "#c0392b", f"Fin {obra_fin.strftime('%d/%m')}", 14, "5,4"))
    etiqueta_hoy = "Fin real" if corte else "Hoy"
    marcas.append((today, "#e0a100", f"{etiqueta_hoy} {today.strftime('%d/%m')} · {pct_hoy:.0f}%", 32, ""))
    for dt, color, texto, ty, dash in marcas:
        px = xt(dt)
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        svg.append(f'<line x1="{px:.1f}" y1="{ty+4}" x2="{px:.1f}" y2="{chart_y1}" stroke="{color}" stroke-width="2"{dash_attr}/>')
        svg.append(f'<text x="{px:.1f}" y="{ty}" font-size="11" font-weight="700" fill="{color}" text-anchor="{anchor(px)}">{texto}</text>')
    px_hoy = xt(today)
    svg.append(f'<circle cx="{px_hoy:.1f}" cy="{y(pct_hoy):.1f}" r="5" fill="#e0a100" stroke="white" stroke-width="1.5"/>')

    # eje de fechas
    svg.append(f'<text x="{chart_x0}" y="{chart_y1+18}" font-size="11" fill="#6b7580">{_fmt(start)}</text>')
    svg.append(f'<text x="{chart_x1}" y="{chart_y1+18}" font-size="11" fill="#6b7580" text-anchor="end">{_fmt(end)}</text>')

    svg.append('</svg>')
    legend = (
        '<div style="display:flex;gap:18px;font-size:12px;color:#6b7580;margin-top:6px;">'
        '<span><span style="display:inline-block;width:18px;border-top:2px dashed #9aa4ab;vertical-align:middle;"></span> Avance planificado</span>'
        '<span><span style="display:inline-block;width:18px;border-top:2.5px solid #33456b;vertical-align:middle;"></span> Avance real</span>'
        '</div>'
    )
    return "".join(svg) + legend


# ---------------------------------------------------------------------------
# Carga diaria: cuántos ítems están "a lavar" cada día, y cuántas bombas
# asignadas suman esos ítems ese día. Una versión según el cronograma
# planificado y otra según las fechas reales de ejecución.
# ---------------------------------------------------------------------------

def _carga_diaria_datos(items_con_bombas, campo_inicio, campo_fin, contar_abiertos_hasta_hoy, corte=None):
    """Devuelve (dias, items_serie, bombas_serie) o None si no hay datos
    suficientes. items_con_bombas: lista de dicts {"item": fila, "bombas": int}."""
    hoy = corte or datetime.now()
    rangos = []
    for d in items_con_bombas:
        it = d["item"]
        ini = _parse(it[campo_inicio])
        if not ini:
            continue
        fin = _parse(it[campo_fin])
        if not fin:
            if not contar_abiertos_hasta_hoy:
                continue
            fin = hoy
        if fin < ini:
            continue
        rangos.append((ini, fin, d["bombas"]))

    if not rangos:
        return None

    start = min(r[0] for r in rangos).date()
    end = max(r[1] for r in rangos).date()
    if start == end:
        end = start + timedelta(days=1)

    dias = []
    cur = start
    while cur <= end:
        dias.append(cur)
        cur += timedelta(days=1)

    items_serie, bombas_serie = [], []
    for day in dias:
        day_ini = datetime.combine(day, datetime.min.time())
        day_fin = day_ini + timedelta(days=1)
        activos = [r for r in rangos if r[0] < day_fin and r[1] >= day_ini]
        items_serie.append(len(activos))
        bombas_serie.append(sum(r[2] for r in activos))

    return dias, items_serie, bombas_serie


def _carga_diaria_svg(dias, items_serie, bombas_serie, width=880):
    max_val = max(max(items_serie, default=0), max(bombas_serie, default=0), 1)
    n = len(dias)

    chart_x0, chart_x1 = 40, width - 20
    chart_y0, chart_y1 = 16, 190
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0

    def x(i):
        return chart_x0 + (i / (n - 1 if n > 1 else 1)) * chart_w

    def y(v):
        return chart_y1 - (v / max_val) * chart_h

    svg = [f'<svg viewBox="0 0 {width} {chart_y1 + 32}" width="100%" style="font-family:inherit;">']

    pasos_y = sorted(set([0, max(1, max_val // 2), max_val]))
    for val in pasos_y:
        gy = y(val)
        svg.append(f'<line x1="{chart_x0}" y1="{gy:.1f}" x2="{chart_x1}" y2="{gy:.1f}" stroke="#eceff1" stroke-width="1"/>')
        svg.append(f'<text x="{chart_x0-6}" y="{gy+3:.1f}" font-size="10" fill="#6b7580" text-anchor="end">{val}</text>')

    pts_items = [(x(i), y(v)) for i, v in enumerate(items_serie)]
    path_items = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts_items)
    svg.append(f'<polyline points="{path_items}" fill="none" stroke="#33456b" stroke-width="2.5"/>')

    hay_bombas = any(bombas_serie)
    if hay_bombas:
        pts_bombas = [(x(i), y(v)) for i, v in enumerate(bombas_serie)]
        path_bombas = " ".join(f"{px:.1f},{py:.1f}" for px, py in pts_bombas)
        svg.append(f'<polyline points="{path_bombas}" fill="none" stroke="#c98a2b" stroke-width="2.5" stroke-dasharray="6,3"/>')

    label_step = max(1, n // 10)
    for i, day in enumerate(dias):
        if i % label_step == 0 or i == n - 1:
            svg.append(f'<text x="{x(i):.1f}" y="{chart_y1+16}" font-size="9" fill="#6b7580" text-anchor="middle">{day.strftime("%d/%m")}</text>')

    svg.append('</svg>')
    legend_items = [
        '<span><span style="display:inline-block;width:18px;border-top:2.5px solid #33456b;vertical-align:middle;"></span> Ítems a lavar</span>'
    ]
    if hay_bombas:
        legend_items.append(
            '<span><span style="display:inline-block;width:18px;border-top:2.5px dashed #c98a2b;vertical-align:middle;"></span> Bombas en uso</span>'
        )
    legend = '<div style="display:flex;gap:18px;font-size:12px;color:#6b7580;margin-top:6px;flex-wrap:wrap;">' + "".join(legend_items) + '</div>'
    return "".join(svg) + legend


def carga_diaria_planificada_svg(items_con_bombas, width=880):
    """Ítems y bombas activos por día, según el cronograma planificado
    (fecha_inicio_plan / fecha_fin_plan)."""
    datos = _carga_diaria_datos(items_con_bombas, "fecha_inicio_plan", "fecha_fin_plan", contar_abiertos_hasta_hoy=False)
    if datos is None:
        return "<p class='subtitle'>Cargá fechas de inicio y fin planificadas en los ítems para ver este gráfico.</p>"
    return _carga_diaria_svg(*datos, width=width)


def carga_diaria_real_svg(items_con_bombas, width=880, corte=None):
    """Ítems y bombas activos por día, según las fechas reales de ejecución
    (fecha_inicio / fecha_fin). Un ítem en curso sin fecha de fin todavía se
    cuenta como activo hasta hoy."""
    datos = _carga_diaria_datos(items_con_bombas, "fecha_inicio", "fecha_fin", contar_abiertos_hasta_hoy=True, corte=corte)
    if datos is None:
        return "<p class='subtitle'>Todavía no hay fechas reales de inicio cargadas en los ítems.</p>"
    return _carga_diaria_svg(*datos, width=width)
