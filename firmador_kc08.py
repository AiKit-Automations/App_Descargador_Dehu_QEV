"""
firmador_kc08.py — Firma por lotes de ampliaciones KC_08 en red.es (humana y explícita).

Módulo aislado del descargador DEHÚ y de la subida a AiKit:
  - No importa `auto.py`, `dehu_client.py` ni `GESTOR_URL`.
  - Solo permite conexiones HTTPS a los tres hosts oficiales de red.es y Cl@ve:
      * portal.gestion.sedepkd.red.gob.es
      * pasarela.clave.gob.es
      * pasarela-ident.clave.gob.es
    Cualquier otro host (incluidas redirecciones HTTP 3xx) se rechaza antes de abrir conexión.
  - Nunca firma «todo lo pendiente»: exige una lista explícita de acuerdos pegada por la persona
    y confirmación expresa tras comprobar el estado real en red.es.
  - El certificado .pfx solo se vuelca a un directorio temporal 0700/0600 mientras dura la sesión
    HTTP con red.es y se borra siempre al cerrar.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import ctypes
import io
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from lxml import html as lxml_html

# ── Hosts permitidos (lista cerrada) ──────────────────────────────────────
PORTAL_HOST = "portal.gestion.sedepkd.red.gob.es"
CLAVE_PROXY_HOST = "pasarela.clave.gob.es"
CLAVE_IDP_HOST = "pasarela-ident.clave.gob.es"
HOSTS_PERMITIDOS = frozenset({PORTAL_HOST, CLAVE_PROXY_HOST, CLAVE_IDP_HOST})

URL_LISTA_KC08 = f"https://{PORTAL_HOST}/adacuerdos/action/inicio?organismo=ER1&tramite=KC_08"
TIMEOUT_SEGUNDOS = 60
MAX_REDIRECCIONES = 10
MAX_SALTOS_CLAVE = 8
HORAS_BORRADOR_ANTIGUO = 48

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

ESTADO_POR_LITERAL = {
    "borrador": "borrador",
    "pendiente firma": "pendiente_firma",
    "pendiente enviar": "pendiente_enviar",
    "enviado": "enviado",
}
ESTADOS_POR_FIRMAR = frozenset({"pendiente_firma", "pendiente_enviar"})

# Patrones de parseo
_RE_ACUERDO_EN_TEXTO = re.compile(
    r"\b(KC/\d{10})\b(?:\s*(?:[\(\[#:]\s*|\t\s*)(\d{6,9})\s*[\)\]]?)?",
    re.IGNORECASE,
)
_RE_NUM_ACUERDO = re.compile(r"^KC/\d{10}$", re.IGNORECASE)
_RE_CAP_BANNER = re.compile(
    r"mostrando\s+l[oa]s\s+(\d{1,3}(?:[.,]\d{3})*)\b.{0,120}?m[áa]s\s+recientes",
    re.IGNORECASE | re.DOTALL,
)
_RE_RUTA_FIRMA_CLAVE = re.compile(r"^/clave-signature/secured/signPost/[0-9A-Za-z]{9}$")
_RE_ACCION_SCRIPT = re.compile(r"""\.attr\(\s*['"]action['"]\s*,\s*['"]([^'"]*)['"]\s*\)""")
_FUNCION_FIRMA_CLAVE = "firmaNoCriptograficaModal"
_CAMPOS_FIRMA_CLAVE = frozenset({"data", "referenceId"})
_TOKEN_CSRF = "OWASP-CSRFTOKEN"
_TEXTO_ERROR_TEMPORAL_CLAVE = "error temporal de comunicación con la plataforma cl@ve"
_SELECTORES_AVISO = (
    "div.error p.lead",
    "#errorModalLongBody",
    "#errorModalLong .modal-body",
    ".alert-danger",
    "#errors",
)
_TIPOS_NO_ENVIABLES = frozenset({"submit", "button", "image", "reset", "file"})
_TIPOS_MARCABLES = frozenset({"checkbox", "radio"})
_RE_DOC_ID = re.compile(
    r"\b(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z]|[A-HJNP-SUVW]\d{7}[0-9A-J])\b", re.IGNORECASE
)
_RE_CORREO = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_TROZOS_SECRETOS = (
    "password",
    "contrasena",
    "token",
    "csrf",
    "saml",
    "relaystate",
    "signature",
    "credential",
    "secret",
    "cookie",
    "jsessionid",
    "pfx",
)
_RE_PAR_SECRETO = re.compile(r"(?P<clave>[\w.-]+)=(?P<valor>[^&\s\"'<>\\]*)")
_MAX_DIAG_LOG_BYTES = 512 * 1024
_MAX_CAPTURAS_ZIP = 10

# Flags Windows SetThreadExecutionState
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


# ── Excepciones ───────────────────────────────────────────────────────────
class FirmadorError(RuntimeError):
    """Error base del firmador KC_08."""


class HostNoPermitidoError(FirmadorError):
    """Se intentó conectar a una dirección fuera de red.es y Cl@ve."""


class AuthClaveError(FirmadorError):
    """Falló el acceso o la firma mediante Cl@ve."""


class ErrorTemporalClave(AuthClaveError):
    """red.es devolvió el error temporal de comunicación con Cl@ve."""


class PaginaInesperadaError(FirmadorError):
    """La página de red.es no tiene la estructura esperada (falla cerrada)."""


# ── Seguridad: validación de hosts y Windows sin suspensión ───────────────
def exigir_host_permitido(url: str) -> str:
    """Garantiza que *url* es HTTPS y apunta exclusivamente a red.es o Cl@ve."""
    partes = urlsplit(url)
    host = (partes.hostname or "").lower()
    if partes.scheme.lower() != "https" or host not in HOSTS_PERMITIDOS:
        raise HostNoPermitidoError(
            f"Dirección rechazada por política de seguridad: {partes.scheme}://{host or '(vacío)'}"
        )
    return url


@contextlib.contextmanager
def _sin_suspension():
    """Evita que Windows suspenda el equipo mientras dura la firma de un lote."""
    if sys.platform != "win32":
        yield
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except Exception:
        yield
        return
    try:
        yield
    finally:
        try:
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
        except Exception:
            pass


# ── Modelos de datos ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class AcuerdoPedido:
    num_acuerdo: str
    id_redes_pedido: int | None = None


@dataclass(frozen=True)
class FilaKC08:
    id_redes: int
    num_acuerdo: str
    estado_label: str
    estado: str | None
    fecha_creacion: datetime | None
    enlace: str | None


@dataclass(frozen=True)
class FormularioPagina:
    accion: str
    metodo: str
    campos: dict[str, str | list[str]]


# ── Parseo de la lista pegada por la usuaria ──────────────────────────────
def parsear_lista_acuerdos(texto: str) -> list[AcuerdoPedido]:
    """Extrae códigos KC/00000xxxxx únicos (y opcionalmente su id_redes) desde texto libre."""
    vistos: dict[str, int | None] = {}
    orden: list[str] = []
    for match in _RE_ACUERDO_EN_TEXTO.finditer(texto or ""):
        acuerdo = match.group(1).upper()
        id_str = match.group(2)
        id_val = int(id_str) if id_str else None
        if acuerdo not in vistos:
            vistos[acuerdo] = id_val
            orden.append(acuerdo)
        elif vistos[acuerdo] is None and id_val is not None:
            vistos[acuerdo] = id_val
    return [AcuerdoPedido(num_acuerdo=a, id_redes_pedido=vistos[a]) for a in orden]


# ── Parseo HTML de red.es (lxml.html, sin BeautifulSoup) ──────────────────
def _normalizar(texto: str | None) -> str:
    crudo = " ".join((texto or "").split())
    plano = unicodedata.normalize("NFKD", crudo).encode("ascii", "ignore").decode("ascii")
    return plano.lower()


def _parsear_fecha(texto: str | None) -> datetime | None:
    limpio = " ".join((texto or "").split())
    if not limpio:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(limpio, fmt)
        except ValueError:
            continue
    return None


def _base_de_pagina(doc: lxml_html.HtmlElement, url_pagina: str) -> str:
    bases = doc.xpath("//base[@href]")
    if bases:
        href = (bases[0].get("href") or "").strip()
        if href:
            return urljoin(url_pagina, href)
    return url_pagina


def _texto_visible(html_texto: str, tope: int = 320) -> str:
    if not (html_texto or "").strip():
        return ""
    try:
        doc = lxml_html.fromstring(html_texto)
    except Exception:
        return ""
    for tag in doc.xpath("//script|//style|//head|//noscript"):
        parent = tag.getparent()
        if parent is not None:
            parent.remove(tag)
    texto = " ".join(doc.text_content().split())
    texto = _RE_DOC_ID.sub("<id>", _RE_CORREO.sub("<correo>", texto))
    return texto[:tope]


def es_respuesta_en_blanco(html_texto: str) -> bool:
    if not (html_texto or "").strip():
        return True
    return not _texto_visible(html_texto, tope=40).strip()


def tiene_banner_recorte(html_texto: str) -> int | None:
    if "recientes" not in (html_texto or "").casefold():
        return None
    texto = _texto_visible(html_texto, tope=20000)
    m = _RE_CAP_BANNER.search(texto)
    if not m:
        return None
    return int(m.group(1).replace(".", "").replace(",", ""))


def parsear_lista_kc08(html_texto: str, url_pagina: str) -> list[FilaKC08]:
    """Parsea la tabla `<table id="solicitud">` de la lista KC_08 por nombres de columna."""
    if not (html_texto or "").strip():
        raise PaginaInesperadaError("red.es devolvió una página vacía al leer la lista KC_08")
    doc = lxml_html.fromstring(html_texto)
    tablas = doc.xpath("//table[@id='solicitud']")
    if not tablas:
        # Lista vacía legítima tiene marco de búsqueda/botón; cualquier otra cosa es página ajena
        texto_plano = _normalizar(doc.text_content())
        if "no existe ninguna" in texto_plano or "no hay elementos que mostrar" in texto_plano:
            return []
        raise PaginaInesperadaError(
            f"La página de la lista KC_08 no trae la tabla de solicitudes ({_texto_visible(html_texto, 160)})"
        )

    tabla = tablas[0]
    cabeceras = tabla.xpath(".//thead//th") or tabla.xpath(".//tr[1]/th")
    idx_acuerdo = idx_estado = idx_fecha = None
    for i, th in enumerate(cabeceras):
        lbl = _normalizar(th.text_content())
        if "acuerdo" in lbl and idx_acuerdo is None:
            idx_acuerdo = i
        elif lbl == "estado" or ("estado" in lbl and idx_estado is None):
            idx_estado = i
        elif "fecha" in lbl and ("creac" in lbl or "alta" in lbl or idx_fecha is None):
            idx_fecha = i

    if idx_acuerdo is None:
        raise PaginaInesperadaError("La tabla KC_08 no contiene la columna de número de acuerdo")

    base = _base_de_pagina(doc, url_pagina)
    filas_tr = tabla.xpath(".//tbody/tr") or tabla.xpath(".//tr[td]")
    resultado: list[FilaKC08] = []
    for tr in filas_tr:
        tds = tr.xpath("./td")
        if idx_acuerdo >= len(tds):
            continue
        celda_num = tds[idx_acuerdo]
        num = " ".join(celda_num.text_content().split()).upper()
        if not _RE_NUM_ACUERDO.match(num):
            continue

        enlaces = celda_num.xpath(".//a[@href]")
        if not enlaces:
            continue
        href = (enlaces[0].get("href") or "").strip()
        url_abs = urljoin(base, href) if href else None
        qs = parse_qs(urlsplit(url_abs or "").query)
        id_vals = qs.get("id") or []
        if not id_vals or not id_vals[0].isdigit():
            continue
        id_redes = int(id_vals[0])

        estado_lbl = (
            " ".join(tds[idx_estado].text_content().split())
            if idx_estado is not None and idx_estado < len(tds)
            else ""
        )
        estado_norm = ESTADO_POR_LITERAL.get(estado_lbl.casefold())
        fecha_txt = (
            " ".join(tds[idx_fecha].text_content().split())
            if idx_fecha is not None and idx_fecha < len(tds)
            else ""
        )
        resultado.append(
            FilaKC08(
                id_redes=id_redes,
                num_acuerdo=num,
                estado_label=estado_lbl,
                estado=estado_norm,
                fecha_creacion=_parsear_fecha(fecha_txt),
                enlace=url_abs,
            )
        )
    return resultado


def extraer_aviso_portal(html_texto: str) -> str | None:
    """Devuelve el primer aviso de error visible pintado por el portal en una 200, o None."""
    if not (html_texto or "").strip():
        return None
    try:
        doc = lxml_html.fromstring(html_texto)
    except Exception:
        return None
    # Comprueba los mismos selectores que PIAE (`portal_ampliacion` y `portal_acuerdos`)
    checks = (
        "//div[contains(concat(' ', normalize-space(@class), ' '), ' error ')]//p[contains(concat(' ', normalize-space(@class), ' '), ' lead ')]",
        "//*[@id='errorModalLongBody']",
        "//*[@id='errorModalLong']//*[contains(concat(' ', normalize-space(@class), ' '), ' modal-body ')]",
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' alert-danger ')]",
        "//*[@id='errors']",
    )
    for xp in checks:
        for el in doc.xpath(xp):
            clases = (el.get("class") or "").split()
            if "d-none" in clases:
                continue
            txt = " ".join(el.text_content().split())
            if txt:
                return txt[:300]
    return None


def _leer_campos_formulario(form: lxml_html.HtmlElement) -> dict[str, str | list[str]]:
    campos: dict[str, str | list[str]] = {}

    def anadir(nombre: str, valor: str) -> None:
        prev = campos.get(nombre)
        if prev is None:
            campos[nombre] = valor
        elif isinstance(prev, list):
            prev.append(valor)
        else:
            campos[nombre] = [prev, valor]

    for el in form.xpath(".//input|.//textarea|.//select"):
        nombre = (el.get("name") or "").strip()
        if not nombre:
            continue
        tag = el.tag.lower()
        if tag == "textarea":
            anadir(nombre, el.text or "")
        elif tag == "select":
            opciones = el.xpath(".//option")
            if not opciones:
                continue
            elegidas = [o for o in opciones if o.get("selected") is not None] or opciones[:1]
            for o in elegidas:
                val = o.get("value")
                anadir(nombre, val if val is not None else (o.text_content() or "").strip())
        else:
            tipo = (el.get("type") or "text").lower()
            if tipo in _TIPOS_NO_ENVIABLES:
                continue
            if tipo in _TIPOS_MARCABLES and el.get("checked") is None:
                continue
            defecto = "on" if tipo in _TIPOS_MARCABLES else ""
            val = el.get("value")
            anadir(nombre, val if val is not None else defecto)
    return campos


def _leer_formulario(form: lxml_html.HtmlElement, doc: lxml_html.HtmlElement, url_pagina: str) -> FormularioPagina:
    accion_cruda = (form.get("action") or "").strip()
    base = _base_de_pagina(doc, url_pagina)
    accion = urljoin(base, accion_cruda) if accion_cruda else url_pagina
    metodo = (form.get("method") or "get").upper()
    return FormularioPagina(accion=accion, metodo=metodo, campos=_leer_campos_formulario(form))


def formulario_clave_en_pagina(html_texto: str, url_pagina: str) -> FormularioPagina | None:
    """Detecta un `<form>` SAMLRequest dirigido a `pasarela.clave.gob.es`."""
    if "SAMLRequest" not in (html_texto or "") or CLAVE_PROXY_HOST not in html_texto:
        return None
    doc = lxml_html.fromstring(html_texto)
    for form in doc.xpath("//form"):
        accion_cruda = (form.get("action") or "").strip()
        if not accion_cruda:
            continue
        accion = urljoin(_base_de_pagina(doc, url_pagina), accion_cruda)
        if (urlsplit(accion).hostname or "").lower() != CLAVE_PROXY_HOST:
            continue
        if form.xpath(".//input[@name='SAMLRequest']"):
            return _leer_formulario(form, doc, url_pagina)
    return None


def _clasificar_formulario_clave(
    html_texto: str, url_pagina: str
) -> tuple[FormularioPagina | None, str | None]:
    """Máquina de estados de los saltos SAML de Cl@ve (idéntica a PIAE `redes_portal.py`)."""
    doc = lxml_html.fromstring(html_texto)
    base = _base_de_pagina(doc, url_pagina)

    def buscar(input_name: str, hosts: tuple[str, ...] | None = None) -> FormularioPagina | None:
        for form in doc.xpath("//form"):
            if not form.xpath(f".//input[@name='{input_name}']"):
                continue
            accion_cruda = (form.get("action") or "").strip()
            if hosts is not None:
                if not accion_cruda:
                    continue
                accion_abs = urljoin(base, accion_cruda)
                if (urlsplit(accion_abs).hostname or "").lower() not in hosts:
                    continue
            return _leer_formulario(form, doc, url_pagina)
        return None

    f = buscar("SAMLResponse", (PORTAL_HOST,))
    if f is not None:
        return f, "portal_response"
    f = buscar("SelectedIdP")
    if f is not None:
        return f, "idp_selector"
    f = buscar("SAMLRequest", (CLAVE_IDP_HOST,))
    if f is not None:
        return f, "idp_request"
    f = buscar("SAMLResponse", (CLAVE_PROXY_HOST,))
    if f is not None:
        return f, "proxy_response"
    return None, None


def formulario_firma_con_clave(html_texto: str, url_pagina: str) -> FormularioPagina | None:
    """Extrae `#clave_sign_form` como `firmaNoCriptograficaModal()` (RAF-002 de PIAE).

    Devuelve None si la página no ofrece la ventana `#claveModal #okSignCheck`.
    Lanza PaginaInesperadaError si la trae con una forma desconocida (falla cerrada).
    """
    doc = lxml_html.fromstring(html_texto)
    if not doc.xpath("//*[@id='claveModal']//*[@id='okSignCheck']"):
        return None
    forms = doc.xpath("//form[@id='clave_sign_form']")
    if not forms:
        raise PaginaInesperadaError("La ventana de firma con Cl@ve no contiene #clave_sign_form")

    acciones: set[str] = set()
    for sc in doc.xpath("//script"):
        txt = sc.text_content() or ""
        if _FUNCION_FIRMA_CLAVE in txt and "clave_sign_form" in txt:
            for m in _RE_ACCION_SCRIPT.findall(txt):
                acciones.add(m.strip())
    if len(acciones) != 1:
        raise PaginaInesperadaError(
            f"El script de firma no trae una sola acción ({len(acciones)})"
        )
    [accion] = acciones
    partes = urlsplit(accion)
    if (
        partes.scheme.lower() != "https"
        or (partes.hostname or "").lower() != PORTAL_HOST
        or partes.query
        or partes.fragment
        or not _RE_RUTA_FIRMA_CLAVE.match(partes.path)
    ):
        raise PaginaInesperadaError(f"La acción de firma con Cl@ve no es la esperada: {accion!r}")

    leido = _leer_formulario(forms[0], doc, url_pagina)
    campos = {k: v for k, v in leido.campos.items() if k != _TOKEN_CSRF}
    if set(campos) != _CAMPOS_FIRMA_CLAVE or not all(campos.values()):
        raise PaginaInesperadaError(
            f"#clave_sign_form contiene {sorted(campos)}, se esperaban data y referenceId"
        )
    return FormularioPagina(accion=accion, metodo="POST", campos=campos)


def destino_pulsar_enviar(html_texto: str, url_pagina: str, texto: str = "Enviar") -> str | FormularioPagina | None:
    """Localiza el enlace o botón «Enviar» (`a.registrar` primero), o None si no está."""
    doc = lxml_html.fromstring(html_texto)
    objetivo = " ".join(texto.split()).casefold()
    controles = []
    for el in doc.xpath("//a|//button|//input"):
        txt = " ".join((el.text_content() or el.get("value") or "").split()).casefold()
        if txt == objetivo:
            controles.append(el)
    if not controles:
        return None
    control = next(
        (c for c in controles if "registrar" in (c.get("class") or "").split()),
        controles[0],
    )
    if control.tag.lower() == "a":
        href = (control.get("href") or "").strip()
        if not href or href.casefold().startswith(("#", "javascript:")):
            raise PaginaInesperadaError("El enlace «Enviar» no apunta a una dirección válida")
        return urljoin(_base_de_pagina(doc, url_pagina), href)

    ancestros = control.xpath("ancestor::form[1]")
    form = ancestros[0] if ancestros else None
    if form is None:
        todos = doc.xpath("//form")
        if len(todos) == 1:
            form = todos[0]
    if form is None:
        raise PaginaInesperadaError("El botón «Enviar» no pertenece a ningún formulario")
    return _leer_formulario(form, doc, url_pagina)


# ── Clasificación de acuerdos frente al listado real de red.es ────────────
def clasificar_comprobacion(
    pedidos: list[AcuerdoPedido],
    filas_portal: list[FilaKC08],
    ahora: datetime | None = None,
) -> dict:
    """Cruza la lista pegada con la tabla real de red.es y clasifica cada acuerdo."""
    ref = ahora or datetime.now()
    corte_antiguo = ref - timedelta(hours=HORAS_BORRADOR_ANTIGUO)

    por_acuerdo: dict[str, list[FilaKC08]] = {}
    for f in filas_portal:
        por_acuerdo.setdefault(f.num_acuerdo.upper(), []).append(f)

    acuerdos_pedidos_set = {p.num_acuerdo.upper() for p in pedidos}
    fuera_de_lista = sum(
        1
        for f in filas_portal
        if f.estado in ESTADOS_POR_FIRMAR and f.num_acuerdo.upper() not in acuerdos_pedidos_set
    )

    items = []
    contadores = {"listos": 0, "antiguos": 0, "enviados": 0, "bloqueados": 0, "no_encontrados": 0}

    for p in pedidos:
        filas = por_acuerdo.get(p.num_acuerdo, [])
        pendientes = [f for f in filas if f.estado in ESTADOS_POR_FIRMAR]
        enviadas = [f for f in filas if f.estado == "enviado"]

        elegida: FilaKC08 | None = None
        if p.id_redes_pedido is not None:
            elegida = next((f for f in filas if f.id_redes == p.id_redes_pedido), None)
            if elegida is None:
                contadores["no_encontrados"] += 1
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": p.id_redes_pedido,
                    "fecha_creacion": "—",
                    "estado_portal": "ID no encontrado",
                    "categoria": "no_encontrado",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": f"No existe la ampliación {p.id_redes_pedido} para {p.num_acuerdo} en red.es",
                })
                continue
            if elegida.estado == "enviado":
                contadores["enviados"] += 1
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": elegida.id_redes,
                    "fecha_creacion": _fmt_fecha(elegida.fecha_creacion),
                    "estado_portal": elegida.estado_label or "Enviado",
                    "categoria": "ya_enviado",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": "Ya figura como «Enviado» en red.es (se salta)",
                })
                continue
            if elegida.estado not in ESTADOS_POR_FIRMAR:
                contadores["no_encontrados"] += 1
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": elegida.id_redes,
                    "fecha_creacion": _fmt_fecha(elegida.fecha_creacion),
                    "estado_portal": elegida.estado_label or "Otro estado",
                    "categoria": "no_encontrado",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": f"La ampliación {elegida.id_redes} está en «{elegida.estado_label}», no pendiente de firma",
                })
                continue
        else:
            if len(pendientes) == 1:
                elegida = pendientes[0]
            elif len(pendientes) > 1:
                contadores["bloqueados"] += 1
                ids_txt = " / ".join(str(f.id_redes) for f in pendientes)
                fechas_txt = ", ".join(_fmt_fecha(f.fecha_creacion) for f in pendientes)
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": None,
                    "id_redes_texto": ids_txt,
                    "fecha_creacion": fechas_txt,
                    "estado_portal": f"{len(pendientes)} pendientes",
                    "categoria": "bloqueado_multiple",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": f"Bloqueado: hay {len(pendientes)} ampliaciones pendientes ({ids_txt}). Indica el ID exacto junto al acuerdo.",
                })
                continue
            elif enviadas:
                mas_reciente = max(enviadas, key=lambda f: f.id_redes)
                contadores["enviados"] += 1
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": mas_reciente.id_redes,
                    "fecha_creacion": _fmt_fecha(mas_reciente.fecha_creacion),
                    "estado_portal": mas_reciente.estado_label or "Enviado",
                    "categoria": "ya_enviado",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": "Sin pendiente de firma; ya consta «Enviado» en red.es (se salta)",
                })
                continue
            else:
                contadores["no_encontrados"] += 1
                items.append({
                    "num_acuerdo": p.num_acuerdo,
                    "id_redes": None,
                    "id_redes_texto": "—",
                    "fecha_creacion": "—",
                    "estado_portal": "Sin pendiente",
                    "categoria": "no_encontrado",
                    "marcado": False,
                    "puede_marcar": False,
                    "detalle": "No aparece ninguna ampliación KC_08 pendiente en red.es",
                })
                continue

        # Elegida está en pendiente_firma o pendiente_enviar
        es_antigua = elegida.fecha_creacion is not None and elegida.fecha_creacion < corte_antiguo
        accion_txt = (
            "Ya firmada: solo pulsar «Enviar»"
            if elegida.estado == "pendiente_enviar"
            else "Firmar con Cl@ve y pulsar «Enviar»"
        )
        if es_antigua:
            contadores["antiguos"] += 1
            items.append({
                "num_acuerdo": p.num_acuerdo,
                "id_redes": elegida.id_redes,
                "id_redes_texto": str(elegida.id_redes),
                "fecha_creacion": _fmt_fecha(elegida.fecha_creacion),
                "estado_portal": elegida.estado_label,
                "estado_codigo": elegida.estado,
                "categoria": "listo_antiguo",
                "marcado": False,
                "puede_marcar": True,
                "detalle": f"Creada hace más de {HORAS_BORRADOR_ANTIGUO} h — desmarcada por seguridad ({accion_txt})",
            })
        else:
            contadores["listos"] += 1
            items.append({
                "num_acuerdo": p.num_acuerdo,
                "id_redes": elegida.id_redes,
                "id_redes_texto": str(elegida.id_redes),
                "fecha_creacion": _fmt_fecha(elegida.fecha_creacion),
                "estado_portal": elegida.estado_label,
                "estado_codigo": elegida.estado,
                "categoria": "listo",
                "marcado": True,
                "puede_marcar": True,
                "detalle": accion_txt,
            })

    return {
        "items": items,
        "contadores": contadores,
        "fuera_de_lista": fuera_de_lista,
        "total_portal": len(filas_portal),
        "comprobado_en": ref.strftime("%H:%M:%S"),
    }


def _fmt_fecha(dt: datetime | None) -> str:
    return dt.strftime("%d/%m/%Y %H:%M") if dt is not None else "—"


# ── Sanitización y trazas de diagnóstico (sin secretos) ───────────────────
def _es_clave_secreta(nombre: str) -> bool:
    plano = _normalizar(nombre)
    return any(t in plano for t in _TROZOS_SECRETOS)


def tapar_url(url: str) -> str:
    """Devuelve *url* con cualquier parámetro sensible sustituido por `***`."""
    partes = urlsplit(str(url or ""))
    if not partes.query:
        return str(url or "")
    pares = [
        (k, "***" if _es_clave_secreta(k) else v)
        for k, v in parse_qsl(partes.query, keep_blank_values=True)
    ]
    return urlunsplit(partes._replace(query=urlencode(pares)))


def tapar_texto(texto: str) -> str:
    """Oculta valores de claves sensibles (tokens, SAML, contraseñas) en mensajes de traza."""
    return _RE_PAR_SECRETO.sub(
        lambda m: f"{m.group('clave')}=***" if _es_clave_secreta(m.group("clave")) else m.group(0),
        str(texto or ""),
    )


def sanear_html_para_diagnostico(html_texto: str) -> str:
    """Limpia un HTML de error antes de guardarlo: tapa todos los campos sensibles."""
    crudo = (html_texto or "")[:200_000]
    if not crudo.strip():
        return ""
    try:
        doc = lxml_html.fromstring(crudo)
    except Exception:
        return tapar_texto(crudo)[:20_000]
    for el in doc.xpath("//input|//textarea"):
        nombre = f"{el.get('name') or ''} {el.get('id') or ''}"
        tipo = (el.get("type") or "").lower()
        if tipo == "password" or _es_clave_secreta(nombre) or (el.get("name") or "") == "data":
            if el.tag.lower() == "input":
                el.set("value", "***TAPADO***")
            else:
                el.text = "***TAPADO***"
    serializado = lxml_html.tostring(doc, encoding="unicode", method="html")
    return tapar_texto(serializado)


def registrar_traza_diagnostico(outputs_dir: str | Path | None, linea: str) -> None:
    """Escribe una línea saneada en `outputs/firmador/diagnostico.log` (rotado si crece)."""
    if not outputs_dir:
        return
    carpeta = Path(outputs_dir) / "firmador"
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / "diagnostico.log"
    try:
        if ruta.exists() and ruta.stat().st_size > _MAX_DIAG_LOG_BYTES:
            prev = ruta.read_bytes()[-_MAX_DIAG_LOG_BYTES // 2 :]
            ruta.write_bytes(prev)
        marca = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        limpia = tapar_texto(linea).replace("\r", " ").replace("\n", " ")[:600]
        with ruta.open("a", encoding="utf-8") as fh:
            fh.write(f"[{marca}] {limpia}\n")
    except OSError:
        pass


def guardar_captura_diagnostico(
    outputs_dir: str | Path | None, etiqueta: str, url: str, html_texto: str
) -> str | None:
    """Guarda una captura HTML saneada en `outputs/firmador/capturas/` para depuración."""
    if not outputs_dir or not (html_texto or "").strip():
        return None
    carpeta = Path(outputs_dir) / "firmador" / "capturas"
    carpeta.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", etiqueta)[:40] or "pagina"
    nombre = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{slug}.html"
    ruta = carpeta / nombre
    cabecera = f"<!-- URL: {tapar_url(url)} -->\n"
    try:
        ruta.write_text(cabecera + sanear_html_para_diagnostico(html_texto), encoding="utf-8")
        # Conservar solo las últimas capturas para no llenar el disco
        existentes = sorted(carpeta.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
        for vieja in existentes[_MAX_CAPTURAS_ZIP:]:
            vieja.unlink(missing_ok=True)
        return nombre
    except OSError:
        return None


def generar_zip_diagnostico(
    outputs_dir: str | Path,
    *,
    ultima_comprobacion: dict | None = None,
    filas_lote: list[dict] | None = None,
    resumen_lote: dict | None = None,
    error_global: str = "",
) -> bytes:
    """Empaqueta logs saneados, CSVs y capturas de error del firmador en un ZIP sin secretos."""
    carpeta = Path(outputs_dir) / "firmador"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        entorno = {
            "generado_en": datetime.now().isoformat(timespec="seconds"),
            "sistema": platform.platform(),
            "python": platform.python_version(),
            "hosts_permitidos": sorted(HOSTS_PERMITIDOS),
            "error_global": tapar_texto(error_global),
            "resumen_ultimo_lote": resumen_lote,
            "contadores_ultima_comprobacion": (
                ultima_comprobacion.get("contadores") if ultima_comprobacion else None
            ),
            "fuera_de_lista": (
                ultima_comprobacion.get("fuera_de_lista") if ultima_comprobacion else None
            ),
        }
        zf.writestr("resumen_entorno.json", json.dumps(entorno, ensure_ascii=False, indent=2))

        for nombre in ("diagnostico.log", "firmas.jsonl"):
            ruta = carpeta / nombre
            if ruta.is_file():
                zf.writestr(nombre, ruta.read_bytes())

        if ultima_comprobacion and ultima_comprobacion.get("items"):
            zf.writestr("ultima_comprobacion.csv", generar_csv_comprobacion(ultima_comprobacion))

        if filas_lote:
            zf.writestr("ultimo_resultado.csv", generar_csv_resumen(filas_lote))

        cap_dir = carpeta / "capturas"
        if cap_dir.is_dir():
            caps = sorted(cap_dir.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
            for cap in caps[:_MAX_CAPTURAS_ZIP]:
                zf.writestr(f"capturas/{cap.name}", cap.read_bytes())

    return buf.getvalue()


# ── Cliente HTTP aislado para red.es + Cl@ve ──────────────────────────────
class ClienteRedesKC08:
    """Sesión mTLS contra red.es y Cl@ve usando el certificado en memoria."""

    def __init__(
        self,
        pfx_b64: str,
        password: str,
        *,
        session: requests.Session | None = None,
        log_cb: Callable[[str], None] | None = None,
        outputs_dir: str | Path | None = None,
    ) -> None:
        self._log_cb = log_cb
        self._outputs_dir = outputs_dir
        self._temp_dir: Path | None = None
        if session is not None:
            self._session = session
            self._owns_session = False
        else:
            self._owns_session = True
            self._session = requests.Session()
            self._session.headers.update(DEFAULT_HEADERS)
            # No heredar proxies externos inesperados de variables de entorno
            self._session.trust_env = False
            self._temp_dir, cert_pem, key_pem = self._materializar_pfx(pfx_b64, password)
            self._session.cert = (str(cert_pem), str(key_pem))

    def _log(self, msg: str) -> None:
        registrar_traza_diagnostico(self._outputs_dir, msg)
        if self._log_cb:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    def _capturar_error(self, etiqueta: str, url: str, html_texto: str) -> None:
        nombre = guardar_captura_diagnostico(self._outputs_dir, etiqueta, url, html_texto)
        if nombre:
            self._log(f"Captura saneada guardada: {nombre}")

    @staticmethod
    def _materializar_pfx(pfx_b64: str, password: str) -> tuple[Path, Path, Path]:
        if not pfx_b64:
            raise AuthClaveError("No hay certificado cargado en la sesión.")
        pfx_bytes = base64.b64decode(pfx_b64)
        pwd_bytes = password.encode("utf-8") if password else None
        try:
            key, cert, extras = pkcs12.load_key_and_certificates(pfx_bytes, pwd_bytes)
        except Exception as exc:
            raise AuthClaveError("No se pudo abrir el certificado .pfx") from exc
        if key is None or cert is None:
            raise AuthClaveError("El archivo .pfx no contiene clave privada y certificado")

        temp_dir = Path(tempfile.mkdtemp(prefix="qev-kc08-"))
        cert_pem = temp_dir / "cert.pem"
        key_pem = temp_dir / "key.pem"
        try:
            chain = cert.public_bytes(serialization.Encoding.PEM)
            for extra in extras or []:
                chain += extra.public_bytes(serialization.Encoding.PEM)
            cert_pem.write_bytes(chain)
            key_pem.write_bytes(
                key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )
            try:
                os.chmod(cert_pem, 0o600)
                os.chmod(key_pem, 0o600)
            except OSError:
                pass
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        return temp_dir, cert_pem, key_pem

    def close(self) -> None:
        if self._owns_session:
            try:
                self._session.close()
            except Exception:
                pass
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None

    def __enter__(self) -> ClienteRedesKC08:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _request_seguro(
        self,
        method: str,
        url: str,
        *,
        data=None,
        referer: str | None = None,
    ) -> requests.Response:
        """Ejecuta una petición siguiendo redirecciones 3xx manualmente, validando cada host."""
        actual_method = method.upper()
        actual_url = exigir_host_permitido(url)
        actual_data = data
        headers = {"Referer": referer} if referer else {}

        for _ in range(MAX_REDIRECCIONES + 1):
            exigir_host_permitido(actual_url)
            t0 = time.monotonic()
            resp = self._session.request(
                actual_method,
                actual_url,
                data=actual_data,
                headers=headers,
                allow_redirects=False,
                timeout=TIMEOUT_SEGUNDOS,
            )
            ms = int((time.monotonic() - t0) * 1000)
            self._log(f"{actual_method} {tapar_url(actual_url)} -> {resp.status_code} ({ms} ms, {len(resp.content)} B)")
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp
            loc = resp.headers.get("Location")
            if not loc:
                return resp
            siguiente = urljoin(actual_url, loc.strip())
            exigir_host_permitido(siguiente)
            if resp.status_code in (301, 302, 303) and actual_method != "HEAD":
                actual_method = "GET"
                actual_data = None
            headers = {"Referer": actual_url}
            actual_url = siguiente

        raise FirmadorError("Demasiadas redirecciones al hablar con red.es")

    def _soltar_cookies_adacuerdos(self) -> None:
        jar = self._session.cookies
        a_borrar = [
            (c.domain, c.path, c.name)
            for c in jar
            if (c.domain or "").lstrip(".").lower() == PORTAL_HOST
            and (c.path == "/adacuerdos" or c.path.startswith("/adacuerdos/"))
        ]
        for dom, path, name in a_borrar:
            try:
                jar.clear(dom, path, name)
            except KeyError:
                pass

    def _caminar_clave(self, form_inicial: FormularioPagina, url_origen: str) -> requests.Response:
        """Recorre la cadena SAML de Cl@ve (login o firma) hasta aterrizar en red.es."""
        resp = self._request_seguro(
            "POST",
            form_inicial.accion,
            data=form_inicial.campos,
            referer=url_origen,
        )
        for _ in range(MAX_SALTOS_CLAVE):
            siguiente, tipo = _clasificar_formulario_clave(resp.text, resp.url)
            if siguiente is None or tipo is None:
                self._capturar_error("clave_inesperada", resp.url, resp.text)
                if resp.status_code != 200:
                    raise AuthClaveError(
                        f"Cl@ve contestó HTTP {resp.status_code} ({_texto_visible(resp.text, 200)})"
                    )
                raise AuthClaveError(
                    "Respuesta inesperada de Cl@ve (sin formulario SAML reconocido)"
                )
            campos = dict(siguiente.campos)
            if tipo == "idp_selector":
                campos["SelectedIdP"] = "AFIRMA"
            resp = self._request_seguro(
                "POST",
                siguiente.accion,
                data=campos,
                referer=resp.url,
            )
            if tipo == "portal_response":
                self._exigir_acceso(resp)
                return resp
        raise AuthClaveError("La cadena de Cl@ve no terminó en el número esperado de saltos")

    @staticmethod
    def _exigir_acceso(resp: requests.Response) -> None:
        if urlsplit(resp.url).path.endswith("/action/errorAcceso"):
            txt = _texto_visible(resp.text, 240)
            if _TEXTO_ERROR_TEMPORAL_CLAVE in txt.casefold():
                raise ErrorTemporalClave(f"red.es devolvió error temporal de Cl@ve: {txt}")
            raise AuthClaveError(f"red.es denegó el acceso tras Cl@ve: {txt}")

    def get_autenticado(self, url: str, *, referer: str | None = None, reintentar: bool = True) -> requests.Response:
        """GET a red.es; si pide entrar por Cl@ve, realiza el acceso (1 reintento en lecturas)."""
        intentos = 2 if reintentar else 1
        ultimo_error: Exception | None = None
        for intento in range(intentos):
            try:
                resp = self._request_seguro("GET", url, referer=referer)
                form_clave = formulario_clave_en_pagina(resp.text, resp.url)
                if form_clave is not None:
                    self._log("Entrando en red.es con Cl@ve…")
                    resp = self._caminar_clave(form_clave, resp.url)
                    if resp.status_code >= 500:
                        self._soltar_cookies_adacuerdos()
                        raise AuthClaveError(f"red.es contestó HTTP {resp.status_code} tras entrar por Cl@ve")
                    # Si Cl@ve aterrizó en otra ruta o sin el trámite pedido, volver a pedir la URL exacta
                    u_ped = urlsplit(url)
                    u_res = urlsplit(resp.url)
                    if u_res.path != u_ped.path or (u_ped.query and u_res.query != u_ped.query):
                        resp = self._request_seguro("GET", url, referer=resp.url)
                if resp.status_code != 200:
                    raise PaginaInesperadaError(f"red.es contestó HTTP {resp.status_code} en {urlsplit(url).path}")
                if formulario_clave_en_pagina(resp.text, resp.url) is not None:
                    raise AuthClaveError("red.es volvió a pedir acceso con Cl@ve tras iniciar sesión")
                return resp
            except (ErrorTemporalClave, AuthClaveError, requests.RequestException) as exc:
                ultimo_error = exc
                if intento + 1 < intentos:
                    self._soltar_cookies_adacuerdos()
                    time.sleep(2.0)
                    continue
                raise
        raise ultimo_error or AuthClaveError("No se pudo leer la página de red.es")

    def leer_lista_kc08(self) -> tuple[requests.Response, list[FilaKC08]]:
        resp = self.get_autenticado(URL_LISTA_KC08, reintentar=True)
        recorte = tiene_banner_recorte(resp.text)
        if recorte is not None:
            raise PaginaInesperadaError(
                f"La lista KC_08 viene recortada a {recorte} filas; no se opera por seguridad"
            )
        return resp, parsear_lista_kc08(resp.text, resp.url)

    def firmar_y_enviar_uno(self, num_acuerdo: str, id_redes: int) -> dict:
        """Firma con Cl@ve y envía una única ampliación KC_08, verificando «Enviado» al final.

        Nunca reintenta automáticamente una escritura (evita dobles envíos).
        """
        # 1. Releer lista y confirmar que sigue pendiente para ese acuerdo
        _, filas = self.leer_lista_kc08()
        fila = next((f for f in filas if f.id_redes == id_redes), None)
        if fila is None:
            return {"estado": "fallida", "motivo": f"La ampliación {id_redes} ya no aparece en la lista KC_08"}
        if fila.num_acuerdo.upper() != num_acuerdo.upper():
            return {
                "estado": "fallida",
                "motivo": f"El ID {id_redes} pertenece a {fila.num_acuerdo}, no a {num_acuerdo}",
            }
        if fila.estado == "enviado":
            return {"estado": "hecha", "motivo": "Ya constaba «Enviado» en red.es"}
        if fila.estado not in ESTADOS_POR_FIRMAR:
            return {
                "estado": "fallida",
                "motivo": f"Estado no firmable en red.es: «{fila.estado_label}»",
            }
        if not fila.enlace:
            return {"estado": "fallida", "motivo": f"La lista no enlaza la ampliación {id_redes}"}

        # 2. Abrir ficha de la ampliación
        pagina = self.get_autenticado(fila.enlace, referer=URL_LISTA_KC08, reintentar=True)
        aviso = extraer_aviso_portal(pagina.text)
        if aviso:
            return {"estado": "fallida", "motivo": f"Aviso de red.es al abrir: {aviso}"}

        # 3. Firmar con Cl@ve si está en «Pendiente firma»
        if fila.estado == "pendiente_firma":
            try:
                form_firma = formulario_firma_con_clave(pagina.text, pagina.url)
            except PaginaInesperadaError as exc:
                self._capturar_error(f"ficha_invalida_{id_redes}", pagina.url, pagina.text)
                return {"estado": "fallida", "motivo": str(exc)}
            if form_firma is None:
                self._capturar_error(f"ficha_sin_clave_{id_redes}", pagina.url, pagina.text)
                return {
                    "estado": "fallida",
                    "motivo": "La ficha no ofrece la firma con Cl@ve esperada (no se ha enviado nada)",
                }
            # POST al endpoint de firma no criptográfica -> redirige/devuelve formulario Cl@ve
            resp_firma = self._request_seguro(
                "POST", form_firma.accion, data=form_firma.campos, referer=pagina.url
            )
            form_clave = formulario_clave_en_pagina(resp_firma.text, resp_firma.url)
            if form_clave is None:
                self._capturar_error(f"firma_sin_clave_{id_redes}", resp_firma.url, resp_firma.text)
                aviso_f = extraer_aviso_portal(resp_firma.text)
                return {
                    "estado": "incierta",
                    "motivo": aviso_f or "La petición de firma no redirigió a Cl@ve",
                }
            vuelta = self._caminar_clave(form_clave, resp_firma.url)
            if es_respuesta_en_blanco(vuelta.text):
                vuelta = self._request_seguro("GET", vuelta.url, referer=resp_firma.url)
            if es_respuesta_en_blanco(vuelta.text):
                return {"estado": "incierta", "motivo": "La vuelta de Cl@ve llegó en blanco dos veces"}
            aviso_vuelta = extraer_aviso_portal(vuelta.text)
            if aviso_vuelta:
                self._capturar_error(f"aviso_vuelta_{id_redes}", vuelta.url, vuelta.text)
                return {"estado": "fallida", "motivo": f"Aviso de red.es tras firmar: {aviso_vuelta}"}
            pagina = vuelta

        # 4. Pulsar «Enviar» si la página lo ofrece (en algunos flujos firmar ya envía)
        try:
            destino_enviar = destino_pulsar_enviar(pagina.text, pagina.url, "Enviar")
        except PaginaInesperadaError as exc:
            return {"estado": "incierta", "motivo": str(exc)}

        if destino_enviar is not None:
            if isinstance(destino_enviar, FormularioPagina):
                resp_env = self._request_seguro(
                    "POST", destino_enviar.accion, data=destino_enviar.campos, referer=pagina.url
                )
            else:
                resp_env = self._request_seguro("GET", destino_enviar, referer=pagina.url)
            aviso_env = extraer_aviso_portal(resp_env.text)
            if aviso_env:
                return {"estado": "incierta", "motivo": f"Aviso tras «Enviar»: {aviso_env}"}

        # 5. Releer la lista y confirmar «Enviado»
        _, filas_despues = self.leer_lista_kc08()
        fila_despues = next((f for f in filas_despues if f.id_redes == id_redes), None)
        if fila_despues is None:
            return {
                "estado": "incierta",
                "motivo": f"Tras firmar, la lista KC_08 no muestra la ampliación {id_redes}",
            }
        if fila_despues.estado == "enviado":
            return {"estado": "hecha", "motivo": "Confirmado «Enviado» en red.es"}
        if fila_despues.estado in ESTADOS_POR_FIRMAR:
            return {
                "estado": "incierta",
                "motivo": f"Sigue en «{fila_despues.estado_label}» tras firmar/enviar",
            }
        return {
            "estado": "fallida",
            "motivo": f"Estado inesperado tras firmar: «{fila_despues.estado_label}»",
        }


# ── Registro local y exportación CSV (sin secretos) ───────────────────────
def registrar_evento_firma(outputs_dir: str | Path, evento: dict) -> None:
    """Añade una línea al registro local `outputs/firmador/firmas.jsonl` (nunca secretos)."""
    carpeta = Path(outputs_dir) / "firmador"
    carpeta.mkdir(parents=True, exist_ok=True)
    limpio = {
        "fecha": datetime.now().isoformat(timespec="seconds"),
        "num_acuerdo": str(evento.get("num_acuerdo", "")),
        "id_redes": evento.get("id_redes"),
        "estado": str(evento.get("estado", "")),
        "motivo": str(evento.get("motivo", ""))[:400],
        "firmante": str(evento.get("firmante", "")),
    }
    with (carpeta / "firmas.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(limpio, ensure_ascii=False) + "\n")


def generar_csv_comprobacion(comprobacion: dict) -> bytes:
    """Genera un CSV UTF-8 con BOM del resultado de la comprobación (sin secretos)."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([
        "Acuerdo",
        "ID red.es",
        "Fecha creacion",
        "Estado en red.es",
        "Categoria",
        "Marcable",
        "Detalle",
        "Comprobado en",
    ])
    hora = str(comprobacion.get("comprobado_en", ""))
    for it in comprobacion.get("items") or []:
        id_txt = it.get("id_redes_texto")
        if not id_txt:
            id_txt = str(it["id_redes"]) if it.get("id_redes") is not None else ""
        writer.writerow([
            it.get("num_acuerdo", ""),
            id_txt,
            it.get("fecha_creacion", ""),
            it.get("estado_portal", ""),
            it.get("categoria", ""),
            "Si" if it.get("puede_marcar") else "No",
            it.get("detalle", ""),
            hora,
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def generar_csv_resumen(resultados: list[dict]) -> bytes:
    """Genera un CSV UTF-8 con BOM listo para abrir en Excel."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(["Acuerdo", "ID red.es", "Resultado", "Detalle", "Hora"])
    for r in resultados:
        writer.writerow([
            r.get("num_acuerdo", ""),
            r.get("id_redes", ""),
            r.get("estado_ui", r.get("estado", "")),
            r.get("motivo", ""),
            r.get("hora", ""),
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


# ── Ejecutor de lote en hilo de fondo (con parada segura) ─────────────────
def ejecutar_lote_firmas(
    *,
    pfx_b64: str,
    password: str,
    firmante: str,
    seleccion: list[dict],
    outputs_dir: str | Path,
    estado_compartido: dict,
    lock: threading.Lock,
    stop_event: threading.Event,
    cliente_factory: Callable[[], ClienteRedesKC08] | None = None,
) -> None:
    """Firma secuencialmente la selección confirmada, actualizando `estado_compartido`."""
    with _sin_suspension():
        try:
            with (
                cliente_factory()
                if cliente_factory is not None
                else ClienteRedesKC08(pfx_b64, password, outputs_dir=outputs_dir)
            ) as cliente:
                for idx, item in enumerate(seleccion):
                    if stop_event.is_set():
                        with lock:
                            for resto in estado_compartido["filas"][idx:]:
                                resto["estado"] = "detenido"
                                resto["estado_ui"] = "Detenido por usuaria"
                                resto["motivo"] = "No se ha tocado"
                        break

                    acuerdo = item["num_acuerdo"]
                    id_redes = int(item["id_redes"])
                    with lock:
                        fila_ui = estado_compartido["filas"][idx]
                        fila_ui["estado"] = "firmando"
                        fila_ui["estado_ui"] = "Firmando con Cl@ve…"
                        fila_ui["motivo"] = "Abriendo ficha, firmando y confirmando en red.es"

                    try:
                        res = cliente.firmar_y_enviar_uno(acuerdo, id_redes)
                    except Exception as exc:
                        res = {"estado": "fallida", "motivo": str(exc)[:300]}

                    hora = datetime.now().strftime("%H:%M:%S")
                    etiqueta = {
                        "hecha": "Confirmado «Enviado»",
                        "incierta": "Revisar en red.es",
                        "fallida": "No firmada",
                    }.get(res["estado"], res["estado"])

                    with lock:
                        fila_ui = estado_compartido["filas"][idx]
                        fila_ui["estado"] = res["estado"]
                        fila_ui["estado_ui"] = etiqueta
                        fila_ui["motivo"] = res["motivo"]
                        fila_ui["hora"] = hora
                        estado_compartido["progreso_actual"] = idx + 1

                    registrar_evento_firma(
                        outputs_dir,
                        {
                            "num_acuerdo": acuerdo,
                            "id_redes": id_redes,
                            "estado": res["estado"],
                            "motivo": res["motivo"],
                            "firmante": firmante,
                        },
                    )
        except Exception as exc:
            with lock:
                estado_compartido["error_global"] = str(exc)[:300]
                for f in estado_compartido["filas"]:
                    if f["estado"] in ("pendiente", "firmando"):
                        f["estado"] = "fallida"
                        f["estado_ui"] = "Error de sesión"
                        f["motivo"] = str(exc)[:240]
        finally:
            with lock:
                hechas = sum(1 for f in estado_compartido["filas"] if f["estado"] == "hecha")
                fallidas = sum(1 for f in estado_compartido["filas"] if f["estado"] == "fallida")
                inciertas = sum(1 for f in estado_compartido["filas"] if f["estado"] == "incierta")
                detenidas = sum(1 for f in estado_compartido["filas"] if f["estado"] == "detenido")
                estado_compartido["resumen"] = {
                    "total": len(estado_compartido["filas"]),
                    "hechas": hechas,
                    "fallidas": fallidas,
                    "inciertas": inciertas,
                    "detenidas": detenidas,
                    "detenido_por_usuario": stop_event.is_set(),
                }
                estado_compartido["procesando"] = False
                estado_compartido["deteniendo"] = False
