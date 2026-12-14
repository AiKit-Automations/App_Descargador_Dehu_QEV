"""
Pruebas sin red del firmador KC_08 (`firmador_kc08.py` + rutas `/api/firmador/*`).
"""

from __future__ import annotations

import ast
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import app as web_app
import firmador_kc08 as fk


# ── Utilidades de portal falso (Red.es + Cl@ve, sin red) ──────────────────
class FakeResponse:
    def __init__(self, url: str, text: str = "", status_code: int = 200, headers: dict | None = None):
        self.url = url
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}
        self.content = text.encode("utf-8")


def _html_lista(filas: list[dict], *, banner: str = "") -> str:
    trs = []
    for f in filas:
        href = f.get("href") or (
            f"action/registro/view?id={f['id']}"
            if f["estado"].casefold() == "enviado"
            else f"action/solicitud/continue?id={f['id']}&estado=LISTO_PARA_FIRMAR"
        )
        trs.append(
            f"<tr><td><a href=\"{href}\">{f['acuerdo']}</a></td>"
            f"<td>{f.get('fecha', '11/12/2026 15:30')}</td>"
            f"<td>{f['estado']}</td></tr>"
        )
    return f"""
    <html><head><base href="https://{fk.PORTAL_HOST}/adacuerdos/"></head>
    <body>
      {banner}
      <table id="solicitud">
        <thead><tr><th>Núm. acuerdo</th><th>Fecha creación</th><th>Estado</th></tr></thead>
        <tbody>{''.join(trs)}</tbody>
      </table>
    </body></html>
    """


def _html_ficha_pendiente_firma(
    *,
    incluir_clave: bool = True,
    accion_script: str = f"https://{fk.PORTAL_HOST}/clave-signature/secured/signPost/B65978004",
    extra_campo: str = "",
) -> str:
    modal = ""
    if incluir_clave:
        modal = f"""
        <div id="claveModal"><input type="checkbox" id="okSignCheck" name="okSignCheck"></div>
        <form id="clave_sign_form" method="post" action="/placeholder">
            <input type="hidden" name="OWASP-CSRFTOKEN" value="SECRETO-CSRF-1234">
            <input type="hidden" name="data" value="PAYLOAD-BASE64">
            <input type="hidden" name="referenceId" value="REF-999">
            {extra_campo}
        </form>
        <script>
            function firmaNoCriptograficaModal() {{
                $('#clave_sign_form').attr('action', '{accion_script}');
                $('#clave_sign_form').submit();
            }}
        </script>
        """
    return f"<html><body><h1>Ampliación KC_08</h1>{modal}</body></html>"


def _html_tras_firma(*, con_enviar: bool = True, id_redes: int = 3770215) -> str:
    btn = (
        f'<a class="btn registrar" href="action/registro/register?id={id_redes}">Enviar</a>'
        if con_enviar
        else "<p>Ampliación enviada correctamente.</p>"
    )
    return f"""
    <html><head><base href="https://{fk.PORTAL_HOST}/adacuerdos/"></head>
    <body>{btn}</body></html>
    """


class FakePortalSession:
    """Simula red.es + pasarela Cl@ve en memoria y registra todas las peticiones."""

    def __init__(
        self,
        filas: list[dict],
        *,
        con_enviar: bool = True,
        blancos_en_vuelta: int = 0,
        dejar_pendiente_tras_enviar: bool = False,
        redirigir_a_host_ajeno: bool = False,
        incluir_clave_en_ficha: bool = True,
        accion_firma_script: str | None = None,
    ):
        self.filas = [dict(f) for f in filas]
        self.con_enviar = con_enviar
        self.blancos_en_vuelta = blancos_en_vuelta
        self.dejar_pendiente_tras_enviar = dejar_pendiente_tras_enviar
        self.redirigir_a_host_ajeno = redirigir_a_host_ajeno
        self.incluir_clave_en_ficha = incluir_clave_en_ficha
        self.accion_firma_script = (
            accion_firma_script
            or f"https://{fk.PORTAL_HOST}/clave-signature/secured/signPost/B65978004"
        )
        self.autenticado = False
        self.cookies = SimpleNamespace()
        self.calls: list[tuple[str, str, dict | None]] = []
        self._id_actual: int | None = None
        self._modo_clave: str = "login"
        self._blancos_restantes = blancos_en_vuelta

    def request(self, method: str, url: str, data=None, headers=None, allow_redirects=False, timeout=60):
        self.calls.append((method, url, dict(data) if isinstance(data, dict) else None))
        partes = urlsplit(url)
        host = (partes.hostname or "").lower()
        path = partes.path

        if self.redirigir_a_host_ajeno:
            return FakeResponse(url, "", status_code=302, headers={"Location": "https://evil.example/steal"})

        # Flujo Cl@ve
        if host == fk.CLAVE_PROXY_HOST and path == "/Proxy2/ServiceProvider":
            return FakeResponse(
                url,
                f'<form action="https://{fk.CLAVE_PROXY_HOST}/Proxy2/ServiceRedirect" method="post">'
                '<input type="hidden" name="SelectedIdP" value=""></form>',
            )
        if host == fk.CLAVE_PROXY_HOST and path == "/Proxy2/ServiceRedirect":
            assert data and data.get("SelectedIdP") == "AFIRMA"
            return FakeResponse(
                url,
                f'<form action="https://{fk.CLAVE_IDP_HOST}/IdP/AuthenticateCitizen" method="post">'
                '<input type="hidden" name="SAMLRequest" value="SAML-IDP"></form>',
            )
        if host == fk.CLAVE_IDP_HOST:
            return FakeResponse(
                url,
                f'<form action="https://{fk.CLAVE_PROXY_HOST}/Proxy2/ResponseRedirect" method="post">'
                '<input type="hidden" name="SAMLResponse" value="SAML-RESP-1"></form>',
            )
        if host == fk.CLAVE_PROXY_HOST and path == "/Proxy2/ResponseRedirect":
            destino = (
                f"https://{fk.PORTAL_HOST}/adacuerdos/action/signclave?id={self._id_actual}"
                if self._modo_clave == "firma"
                else f"https://{fk.PORTAL_HOST}/adacuerdos/action/acs"
            )
            return FakeResponse(
                url,
                f'<form action="{destino}" method="post">'
                '<input type="hidden" name="SAMLResponse" value="SAML-RESP-2"></form>',
            )

        # Portal red.es
        if host == fk.PORTAL_HOST:
            if path == "/adacuerdos/action/acs":
                self.autenticado = True
                return FakeResponse(url, "", status_code=302, headers={"Location": fk.URL_LISTA_KC08})

            if path == "/adacuerdos/action/inicio":
                if not self.autenticado:
                    self._modo_clave = "login"
                    return FakeResponse(
                        url,
                        f'<form action="https://{fk.CLAVE_PROXY_HOST}/Proxy2/ServiceProvider" method="post">'
                        '<input type="hidden" name="SAMLRequest" value="SAML-LOGIN"></form>',
                    )
                return FakeResponse(url, _html_lista(self.filas))

            if path == "/adacuerdos/action/solicitud/continue":
                id_val = int(parse_qs(partes.query)["id"][0])
                self._id_actual = id_val
                fila = next(f for f in self.filas if f["id"] == id_val)
                if fila["estado"].casefold() == "pendiente enviar":
                    return FakeResponse(url, _html_tras_firma(con_enviar=True, id_redes=id_val))
                return FakeResponse(
                    url,
                    _html_ficha_pendiente_firma(
                        incluir_clave=self.incluir_clave_en_ficha,
                        accion_script=self.accion_firma_script,
                    ),
                )

            if path.startswith("/clave-signature/secured/signPost/"):
                self._modo_clave = "firma"
                return FakeResponse(
                    url,
                    f'<form action="https://{fk.CLAVE_PROXY_HOST}/Proxy2/ServiceProvider" method="post">'
                    '<input type="hidden" name="SAMLRequest" value="SAML-SIGN"></form>',
                )

            if path == "/adacuerdos/action/signclave":
                if self._blancos_restantes > 0:
                    self._blancos_restantes -= 1
                    return FakeResponse(url, "   ")
                if not self.con_enviar and not self.dejar_pendiente_tras_enviar:
                    for f in self.filas:
                        if f["id"] == self._id_actual:
                            f["estado"] = "Enviado"
                return FakeResponse(url, _html_tras_firma(con_enviar=self.con_enviar, id_redes=self._id_actual))

            if path == "/adacuerdos/action/registro/register":
                id_val = int(parse_qs(partes.query)["id"][0])
                if not self.dejar_pendiente_tras_enviar:
                    for f in self.filas:
                        if f["id"] == id_val:
                            f["estado"] = "Enviado"
                return FakeResponse(url, "<html><body>Registrado</body></html>")

        raise AssertionError(f"Petición no esperada en el portal falso: {method} {url}")

    def close(self):
        pass


# ── 1. Parseo de lista pegada ─────────────────────────────────────────────
def test_parsear_lista_acuerdos_texto_libre_y_duplicados():
    texto = """
    Hola Eli, te paso los de hoy:
    - kc/0000027011 (3770215)
    - KC/0000027184 #3770218
    - KC/0000027011   (duplicado)
    KC/0000031469\t3770221
    KD/0000999999 (KD no entra aquí)
    KC/123 (demasiado corto)
    KC/0000036947
    """
    pedidos = fk.parsear_lista_acuerdos(texto)
    assert [(p.num_acuerdo, p.id_redes_pedido) for p in pedidos] == [
        ("KC/0000027011", 3770215),
        ("KC/0000027184", 3770218),
        ("KC/0000031469", 3770221),
        ("KC/0000036947", None),
    ]


# ── 2. Seguridad: lista cerrada de hosts y aislamiento del módulo ─────────
@pytest.mark.parametrize(
    "url_prohibida",
    [
        "https://clasificador-dehu-v2-production.up.railway.app/login-password",
        "https://evil.example/phish",
        f"http://{fk.PORTAL_HOST}/adacuerdos/action/inicio",
        "https://portal.gestion.sedepkd.red.gob.es.evil.com/adacuerdos/",
        "file:///etc/passwd",
    ],
)
def test_exigir_host_permitido_rechaza_cualquier_destino_ajeno(url_prohibida):
    with pytest.raises(fk.HostNoPermitidoError):
        fk.exigir_host_permitido(url_prohibida)


def test_redireccion_a_host_ajeno_se_bloquea_antes_de_salir():
    sesion = FakePortalSession([], redirigir_a_host_ajeno=True)
    cliente = fk.ClienteRedesKC08("", "", session=sesion)
    with pytest.raises(fk.HostNoPermitidoError):
        cliente.leer_lista_kc08()
    assert len(sesion.calls) == 1
    assert all("evil.example" not in c[1] for c in sesion.calls)


def test_modulo_firmador_no_importa_auto_ni_referencia_gestor():
    ruta = Path(fk.__file__)
    codigo = ruta.read_text(encoding="utf-8")
    arbol = ast.parse(codigo)
    imports = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            imports.update(a.name for a in nodo.names)
        elif isinstance(nodo, ast.ImportFrom) and nodo.module:
            imports.add(nodo.module)
    assert "auto" not in imports
    assert "dehu_client" not in imports
    assert "railway.app" not in codigo
    assert "clasificador-dehu" not in codigo


# ── 3. Parseo HTML y clasificación frente a red.es ────────────────────────
def test_clasificar_comprobacion_todos_los_casos_y_fuera_de_lista():
    ahora = datetime(2026, 12, 11, 16, 0)
    filas = [
        fk.FilaKC08(3770215, "KC/0000027011", "Pendiente firma", "pendiente_firma", ahora - timedelta(hours=1), "u1"),
        fk.FilaKC08(3770224, "KC/0000036947", "Pendiente enviar", "pendiente_enviar", ahora - timedelta(hours=2), "u2"),
        fk.FilaKC08(3768102, "KC/0000043804", "Pendiente firma", "pendiente_firma", ahora - timedelta(days=5), "u3"),
        fk.FilaKC08(3770190, "KC/0000045210", "Enviado", "enviado", ahora - timedelta(hours=3), "u4"),
        fk.FilaKC08(3763681, "KC/0000026727", "Pendiente firma", "pendiente_firma", ahora - timedelta(days=30), "u5"),
        fk.FilaKC08(3770229, "KC/0000026727", "Pendiente firma", "pendiente_firma", ahora - timedelta(minutes=20), "u6"),
        # Borradores ajenos a la lista pegada (no deben tocarse)
        fk.FilaKC08(3760001, "KC/0000099991", "Pendiente firma", "pendiente_firma", ahora - timedelta(days=10), "u7"),
        fk.FilaKC08(3760002, "KC/0000099992", "Pendiente enviar", "pendiente_enviar", ahora - timedelta(days=9), "u8"),
    ]
    pedidos = [
        fk.AcuerdoPedido("KC/0000027011"),
        fk.AcuerdoPedido("KC/0000036947"),
        fk.AcuerdoPedido("KC/0000043804"),
        fk.AcuerdoPedido("KC/0000045210"),
        fk.AcuerdoPedido("KC/0000026727"),  # sin ID -> bloqueado por 2 borradores
        fk.AcuerdoPedido("KC/0000047540"),  # no existe
    ]
    res = fk.clasificar_comprobacion(pedidos, filas, ahora=ahora)
    por_ac = {it["num_acuerdo"]: it for it in res["items"]}

    assert res["fuera_de_lista"] == 2
    assert res["contadores"] == {
        "listos": 2,
        "antiguos": 1,
        "enviados": 1,
        "bloqueados": 1,
        "no_encontrados": 1,
    }
    assert por_ac["KC/0000027011"]["categoria"] == "listo" and por_ac["KC/0000027011"]["marcado"] is True
    assert por_ac["KC/0000036947"]["categoria"] == "listo" and por_ac["KC/0000036947"]["marcado"] is True
    assert por_ac["KC/0000043804"]["categoria"] == "listo_antiguo" and por_ac["KC/0000043804"]["marcado"] is False
    assert por_ac["KC/0000043804"]["puede_marcar"] is True
    assert por_ac["KC/0000045210"]["categoria"] == "ya_enviado" and por_ac["KC/0000045210"]["puede_marcar"] is False
    assert por_ac["KC/0000026727"]["categoria"] == "bloqueado_multiple" and por_ac["KC/0000026727"]["puede_marcar"] is False
    assert por_ac["KC/0000047540"]["categoria"] == "no_encontrado" and por_ac["KC/0000047540"]["puede_marcar"] is False

    # Con ID explícito sí desambigua el acuerdo con 2 borradores
    res_id = fk.clasificar_comprobacion([fk.AcuerdoPedido("KC/0000026727", 3770229)], filas, ahora=ahora)
    assert res_id["items"][0]["categoria"] == "listo"
    assert res_id["items"][0]["id_redes"] == 3770229
    assert res_id["items"][0]["marcado"] is True


def test_banner_recorte_rechaza_lista_incompleta():
    html = _html_lista([], banner="<p>Mostrando las 150 ampliaciones más recientes</p>")
    assert fk.tiene_banner_recorte(html) == 150


# ── 4. Firma real simulada (Cl@ve + Enviar + relectura) ───────────────────
def test_firmar_y_enviar_uno_flujo_completo_pendiente_firma():
    sesion = FakePortalSession([{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}])
    cliente = fk.ClienteRedesKC08("", "", session=sesion)
    res = cliente.firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert res["estado"] == "hecha"

    # Comprueba que el POST de firma quitó OWASP-CSRFTOKEN y envió solo data y referenceId
    post_firma = next(c for c in sesion.calls if "/clave-signature/secured/signPost/" in c[1])
    assert post_firma[0] == "POST"
    assert set(post_firma[2].keys()) == {"data", "referenceId"}
    assert "OWASP-CSRFTOKEN" not in post_firma[2]


def test_firmar_pendiente_enviar_salta_clave_y_pulsa_enviar():
    sesion = FakePortalSession([{"id": 3770224, "acuerdo": "KC/0000036947", "estado": "Pendiente enviar"}])
    cliente = fk.ClienteRedesKC08("", "", session=sesion)
    res = cliente.firmar_y_enviar_uno("KC/0000036947", 3770224)
    assert res["estado"] == "hecha"
    assert not any("signPost" in c[1] for c in sesion.calls)
    assert any("registro/register" in c[1] for c in sesion.calls)


def test_firmar_cuando_clave_ya_envia_sin_boton_enviar():
    sesion = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        con_enviar=False,
    )
    cliente = fk.ClienteRedesKC08("", "", session=sesion)
    res = cliente.firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert res["estado"] == "hecha"
    assert not any("registro/register" in c[1] for c in sesion.calls)


def test_vuelta_en_blanco_relee_una_vez_y_dos_blancos_es_incierta():
    sesion_ok = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        blancos_en_vuelta=1,
    )
    assert fk.ClienteRedesKC08("", "", session=sesion_ok).firmar_y_enviar_uno("KC/0000027011", 3770215)["estado"] == "hecha"

    sesion_mal = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        blancos_en_vuelta=2,
    )
    res = fk.ClienteRedesKC08("", "", session=sesion_mal).firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert res["estado"] == "incierta"
    assert "blanco" in res["motivo"]


def test_ficha_sin_clave_o_accion_sospechosa_falla_cerrada_sin_escribir():
    s1 = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        incluir_clave_en_ficha=False,
    )
    r1 = fk.ClienteRedesKC08("", "", session=s1).firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert r1["estado"] == "fallida"
    assert not any("signPost" in c[1] for c in s1.calls)

    s2 = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        accion_firma_script="https://otro-host.example/signPost/B65978004",
    )
    r2 = fk.ClienteRedesKC08("", "", session=s2).firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert r2["estado"] == "fallida"
    assert not any("otro-host" in c[1] for c in s2.calls)


def test_si_sigue_pendiente_tras_enviar_marca_incierta():
    sesion = FakePortalSession(
        [{"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"}],
        dejar_pendiente_tras_enviar=True,
    )
    res = fk.ClienteRedesKC08("", "", session=sesion).firmar_y_enviar_uno("KC/0000027011", 3770215)
    assert res["estado"] == "incierta"


# ── 5. Lote con parada segura, rutas Flask y registro sin secretos ────────
def test_lote_detener_no_toca_los_restantes_ni_guarda_secretos(tmp_path):
    filas_portal = [
        {"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma"},
        {"id": 3770218, "acuerdo": "KC/0000027184", "estado": "Pendiente firma"},
    ]
    sesion = FakePortalSession(filas_portal)
    stop_event = threading.Event()
    lock = threading.Lock()
    estado = {
        "procesando": True,
        "deteniendo": False,
        "progreso_actual": 0,
        "progreso_total": 2,
        "filas": [
            {"num_acuerdo": "KC/0000027011", "id_redes": 3770215, "estado": "pendiente", "estado_ui": "En cola", "motivo": "", "hora": "—"},
            {"num_acuerdo": "KC/0000027184", "id_redes": 3770218, "estado": "pendiente", "estado_ui": "En cola", "motivo": "", "hora": "—"},
        ],
        "resumen": None,
        "error_global": "",
    }

    class ClienteQueParaEnElPrimero(fk.ClienteRedesKC08):
        def firmar_y_enviar_uno(self, num_acuerdo: str, id_redes: int) -> dict:
            r = super().firmar_y_enviar_uno(num_acuerdo, id_redes)
            stop_event.set()
            return r

    fk.ejecutar_lote_firmas(
        pfx_b64="PFX-SECRETO-B64",
        password="CLAVE-SUPER-SECRETA",
        firmante="JOAN MARIA ORUS VALLS",
        seleccion=[
            {"num_acuerdo": "KC/0000027011", "id_redes": 3770215},
            {"num_acuerdo": "KC/0000027184", "id_redes": 3770218},
        ],
        outputs_dir=tmp_path,
        estado_compartido=estado,
        lock=lock,
        stop_event=stop_event,
        cliente_factory=lambda: ClienteQueParaEnElPrimero("", "", session=sesion),
    )

    assert estado["procesando"] is False
    assert estado["resumen"]["hechas"] == 1
    assert estado["resumen"]["detenidas"] == 1
    assert estado["resumen"]["detenido_por_usuario"] is True
    # El segundo acuerdo siguió intacto en red.es
    assert filas_portal[1]["estado"] == "Pendiente firma"

    # El registro local nunca guarda secretos ni contraseñas
    log_path = tmp_path / "firmador" / "firmas.jsonl"
    contenido = log_path.read_text(encoding="utf-8")
    assert "CLAVE-SUPER-SECRETA" not in contenido
    assert "PFX-SECRETO-B64" not in contenido
    assert "SECRETO-CSRF" not in contenido
    lineas = [json.loads(l) for l in contenido.splitlines() if l.strip()]
    assert len(lineas) == 1 and lineas[0]["num_acuerdo"] == "KC/0000027011" and lineas[0]["estado"] == "hecha"


def test_rutas_flask_exigen_confirmacion_y_comprobacion_previa(monkeypatch, tmp_path):
    web_app.app.config["TESTING"] = True
    monkeypatch.setattr(web_app, "OUTPUTS_DIR", str(tmp_path))
    web_app.cert_storage.clear()
    with web_app.firmador_lock:
        web_app.firmador_estado.update(
            procesando=False,
            deteniendo=False,
            progreso_actual=0,
            progreso_total=0,
            filas=[],
            resumen=None,
            error_global="",
            ultima_comprobacion={},
            ultima_comprobacion_resultado=None,
        )

    sesion_falsa = FakePortalSession([
        {"id": 3770215, "acuerdo": "KC/0000027011", "estado": "Pendiente firma", "fecha": datetime.now().strftime("%d/%m/%Y %H:%M")},
        {"id": 3760001, "acuerdo": "KC/0000099991", "estado": "Pendiente firma", "fecha": "01/11/2026 10:00"},
    ])
    monkeypatch.setattr(
        web_app,
        "_crear_cliente_firmador",
        lambda _ctx: fk.ClienteRedesKC08("", "", session=sesion_falsa),
    )

    client = web_app.app.test_client()
    with client.session_transaction() as sess:
        sess["nif"] = "12345678A"
        sess["nombre"] = "JOAN MARIA ORUS VALLS"
        sess["cif_empresa"] = "B65978004"
        sess["session_id"] = "sid-test"
    web_app.cert_storage["sid-test"] = {"pfx_b64": "QQ==", "pfx_pwd": "secreta", "cif_empresa": "B65978004"}

    # Sin comprobar antes, exportar comprobación CSV devuelve 404
    assert client.get("/api/firmador/comprobar-csv").status_code == 404

    # Sin comprobar antes, iniciar se rechaza
    r0 = client.post(
        "/api/firmador/iniciar",
        json={"confirmado": True, "seleccion": [{"num_acuerdo": "KC/0000027011", "id_redes": 3770215}]},
    )
    assert r0.status_code == 400

    # Comprobar solo el acuerdo de nuestra lista
    rc = client.post("/api/firmador/comprobar", json={"texto": "KC/0000027011\nKC/0000047540"})
    assert rc.status_code == 200
    dc = rc.get_json()
    assert dc["exito"] is True
    assert dc["fuera_de_lista"] == 1
    assert dc["items"][0]["categoria"] == "listo"

    # Exportar comprobación CSV antes de firmar (sin secretos y con todos los acuerdos comprobados)
    r_comp_csv = client.get("/api/firmador/comprobar-csv")
    assert r_comp_csv.status_code == 200
    comp_txt = r_comp_csv.data.decode("utf-8-sig")
    assert "Acuerdo;ID red.es;Fecha creacion;Estado en red.es;Categoria;Marcable;Detalle;Comprobado en" in comp_txt
    assert "KC/0000027011;3770215;" in comp_txt
    assert "KC/0000047540" in comp_txt and "no_encontrado" in comp_txt
    assert "KC/0000099991" not in comp_txt
    assert "secreta" not in comp_txt

    # Sin confirmación explícita -> 400
    r_no_conf = client.post(
        "/api/firmador/iniciar",
        json={"confirmado": False, "seleccion": [{"num_acuerdo": "KC/0000027011", "id_redes": 3770215}]},
    )
    assert r_no_conf.status_code == 400

    # Intentar colar el acuerdo fuera de lista -> 400
    r_ajeno = client.post(
        "/api/firmador/iniciar",
        json={"confirmado": True, "seleccion": [{"num_acuerdo": "KC/0000099991", "id_redes": 3760001}]},
    )
    assert r_ajeno.status_code == 400

    # Con confirmación y acuerdo comprobado -> 200 y termina en hecha
    r_ok = client.post(
        "/api/firmador/iniciar",
        json={"confirmado": True, "seleccion": [{"num_acuerdo": "KC/0000027011", "id_redes": 3770215}]},
    )
    assert r_ok.status_code == 200

    for _ in range(50):
        st = client.get("/api/firmador/estado").get_json()
        if not st["procesando"]:
            break
        time.sleep(0.05)
    assert st["procesando"] is False
    assert st["resumen"]["hechas"] == 1
    assert "secreta" not in json.dumps(st)

    # Descarga de resumen CSV
    csv_resp = client.get("/api/firmador/csv")
    assert csv_resp.status_code == 200
    assert "KC/0000027011" in csv_resp.data.decode("utf-8-sig")

    # Exportar diagnóstico ZIP: contiene entorno, firmas y CSVs, sin secretos
    import io, zipfile
    diag_resp = client.get("/api/firmador/diagnostico")
    assert diag_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(diag_resp.data)) as zf:
        nombres = set(zf.namelist())
        assert "resumen_entorno.json" in nombres
        assert "firmas.jsonl" in nombres
        assert "ultima_comprobacion.csv" in nombres
        assert "ultimo_resultado.csv" in nombres
        for n in nombres:
            contenido = zf.read(n).decode("utf-8", errors="ignore")
            assert "secreta" not in contenido
            assert "SECRETO-CSRF" not in contenido
            assert "auto_config" not in n


def test_diagnostico_sanea_html_de_error_y_tapa_secretos(tmp_path):
    html_con_secretos = """
    <html><body>
      <form id="clave_sign_form" action="https://portal.gestion.sedepkd.red.gob.es/x?OWASP-CSRFTOKEN=TOK-999">
        <input type="hidden" name="OWASP-CSRFTOKEN" value="MI-TOKEN-CSRF">
        <input type="hidden" name="SAMLResponse" value="MI-SAML-SECRETO">
        <input type="hidden" name="data" value="PAYLOAD-PRIVADO">
        <input type="password" name="pwd" value="CLAVE-DE-PRUEBA">
        <input type="text" name="acuerdo" value="KC/0000027011">
      </form>
    </body></html>
    """
    nombre = fk.guardar_captura_diagnostico(
        tmp_path,
        "ficha_invalida_3770215",
        "https://portal.gestion.sedepkd.red.gob.es/adacuerdos/action/solicitud/continue?id=3770215&OWASP-CSRFTOKEN=TOK-URL",
        html_con_secretos,
    )
    assert nombre is not None
    fk.registrar_traza_diagnostico(tmp_path, "POST /x?token=TOK-LOG&password=CLAVE-LOG -> 500")

    import io, zipfile
    zip_bytes = fk.generar_zip_diagnostico(tmp_path)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert f"capturas/{nombre}" in zf.namelist()
        assert "diagnostico.log" in zf.namelist()
        todo = "\n".join(zf.read(n).decode("utf-8", errors="ignore") for n in zf.namelist())
        for secreto in ("MI-TOKEN-CSRF", "MI-SAML-SECRETO", "PAYLOAD-PRIVADO", "CLAVE-DE-PRUEBA", "TOK-999", "TOK-URL", "TOK-LOG", "CLAVE-LOG"):
            assert secreto not in todo
        assert "KC/0000027011" in todo
        assert "***TAPADO***" in todo
