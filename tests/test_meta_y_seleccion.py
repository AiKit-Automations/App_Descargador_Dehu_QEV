"""
Pruebas de metadata DEHÚ de cierre/comparecencia (meta.json + registro.json)
y de la selección por categoría en la pantalla manual (templates/index.html).
"""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as aplicacion  # noqa: E402
import auto  # noqa: E402
import descarga  # noqa: E402
from dehu_client import DEHuClient, DEHuConfig  # noqa: E402
from tests.test_auto import (  # noqa: E402
    AEAT,
    GESTOR_PASSWORD,
    PFX_PASSWORD,
    RED_ES,
    DehuFalso,
    GestorFalso,
    Respuesta,
    _item,
    _zip_bytes,
    entorno,  # noqa: F401
    pfx_b64,  # noqa: F401
)


def _leer_meta_de_bytes(zip_bytes: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
        assert 'meta.json' in zf.namelist()
        return json.loads(zf.read('meta.json').decode('utf-8'))


def _leer_meta_de_ruta(zip_path: str) -> dict:
    with zipfile.ZipFile(zip_path, 'r') as zf:
        assert 'meta.json' in zf.namelist()
        return json.loads(zf.read('meta.json').decode('utf-8'))


class DehuConMetadata(DehuFalso):
    """DehuFalso ampliado con estado, fechaUltimoEstado, csvResguardo y fechaComparecencia."""

    def __init__(self, pendientes=(), realizadas=(), xml_extra_por_id=None, tipo_doc_por_id=None):
        super().__init__(pendientes=pendientes, realizadas=realizadas)
        self.xml_extra_por_id = dict(xml_extra_por_id or {})
        self.tipo_doc_por_id = dict(tipo_doc_por_id or {})

    def _listado(self, items):
        partes = []
        for i in items:
            extras = ''
            for tag in ('estado', 'fechaUltimoEstado', 'csvResguardo', 'fechaComparecencia'):
                if i.get(tag):
                    extras += f'<{tag}>{i[tag]}</{tag}>'
            partes.append(
                f"<item><identificador>{i['identificador']}</identificador>"
                f"<codigoOrigen>{i['codigoOrigen']}</codigoOrigen><concepto>{i['concepto']}</concepto>"
                f"<tipoEnvio>{i['tipoEnvio']}</tipoEnvio>"
                f"<fechaPuestaDisposicion>{i['fechaPuestaDisposicion']}</fechaPuestaDisposicion>"
                f"<organismoEmisor><codigoOrganismo>{i['emisor'][0]}</codigoOrganismo>"
                f"<nombreOrganismo>{i['emisor'][1]}</nombreOrganismo></organismoEmisor>"
                f"<vinculo>1</vinculo><titular><nifTitular>B11111111</nifTitular>"
                f"<nombreTitular>CLIENTE DE PRUEBA SL</nombreTitular></titular>{extras}</item>"
            )
        return self._xml_codigo('200', 'OK', ''.join(partes))

    def _documento(self, ident):
        extra = self.xml_extra_por_id.get(ident, '')
        modo = self.tipo_doc_por_id.get(ident, 'zip')
        if modo == 'pdf':
            nombre = f'{ident}.pdf'
            payload = b'%PDF-1.4 suelto'
            ctype = 'application/pdf'
        else:
            nombre = f'{ident}.zip'
            payload = _zip_bytes(f'{ident}.pdf')
            ctype = 'application/zip'
        xml = self._xml_codigo('200', 'OK', f'<nombre>{nombre}</nombre>{extra}')
        cuerpo = (
            b'--b\r\nContent-Type: application/xop+xml\r\n\r\n' + xml
            + f'\r\n--b\r\nContent-Type: {ctype}\r\nContent-Transfer-Encoding: base64\r\n\r\n'.encode()
            + base64.b64encode(payload) + b'\r\n--b--\r\n'
        )
        return Respuesta(cuerpo, 'multipart/related; boundary="b"')


# ── Fix A: metadata DEHÚ en meta.json y registro.json ──


def test_meta_y_registro_preservan_cierre_en_realizadas_y_pendientes(entorno):
    entorno.permitir_aceptar(True)
    pend_notif = _item('PN1', '2')
    pend_com = _item('PC1', '1')
    real_exp = {
        **_item('RE1', '2'),
        'estado': 'EXPIRADA',
        'fechaUltimoEstado': '2026-11-20T23:59:59+01:00',
    }
    real_acep = {
        **_item('RA1', '2'),
        'estado': 'Aceptada',
        'csvResguardo': 'CSV-ITEM-RA1',
    }
    dehu = DehuConMetadata(
        pendientes=[pend_notif, pend_com],
        realizadas=[real_exp, real_acep],
        xml_extra_por_id={
            'PN1': '<csvResguardo>CSV-LIVE-PN1</csvResguardo>',
            'RA1': '<fechaUltimoEstado>2026-11-15T11:30:00+01:00</fechaUltimoEstado>'
                   '<descripcionEstadoActual>ACEPTADA</descripcionEstadoActual>',
            'RE1': '<fechaUltimoEstado>2026-11-21T00:00:00+01:00</fechaUltimoEstado>'
                   '<descripcionEstadoActual>EXPIRADA</descripcionEstadoActual>',
        },
        tipo_doc_por_id={'PC1': 'pdf'},
    )

    r = entorno.pasada(dehu)
    assert r['bajados'] == 4 and r['entregados'] == 4

    # 1. Notificación pendiente aceptada en vivo (PeticionAcceso): ACEPTADA + comparecencia + CSV
    meta_pn1 = _leer_meta_de_bytes(GestorFalso.recibidos['PN1.zip'])
    assert meta_pn1['estado'] == 'ACEPTADA'
    assert meta_pn1['csv_resguardo'] == 'CSV-LIVE-PN1'
    assert meta_pn1['fecha_comparecencia'].endswith('+00:00')
    assert meta_pn1['fecha_ultimo_estado'] == meta_pn1['fecha_comparecencia']

    # 2. Comunicación pendiente (PDF suelto envuelto en ZIP): LEIDA, sin inventar fecha_comparecencia
    meta_pc1 = _leer_meta_de_bytes(GestorFalso.recibidos['PC1.pdf.zip'])
    assert meta_pc1['estado'] == 'LEIDA'
    assert meta_pc1['fecha_ultimo_estado'].endswith('+00:00')
    assert 'fecha_comparecencia' not in meta_pc1
    assert 'csv_resguardo' not in meta_pc1

    # 3. Realizada EXPIRADA: conserva estado y fecha_ultimo_estado, NO inventa fecha_comparecencia
    meta_re1 = _leer_meta_de_bytes(GestorFalso.recibidos['RE1.zip'])
    assert meta_re1['estado'] == 'EXPIRADA'
    assert meta_re1['fecha_ultimo_estado'] == '2026-11-21T00:00:00+01:00'
    assert 'fecha_comparecencia' not in meta_re1
    assert 'csv_resguardo' not in meta_re1

    # 4. Realizada ACEPTADA: conserva estado, fecha_ultimo_estado y csvResguardo del listado
    meta_ra1 = _leer_meta_de_bytes(GestorFalso.recibidos['RA1.zip'])
    assert meta_ra1['estado'] == 'ACEPTADA'
    assert meta_ra1['fecha_ultimo_estado'] == '2026-11-15T11:30:00+01:00'
    assert meta_ra1['csv_resguardo'] == 'CSV-ITEM-RA1'
    assert 'fecha_comparecencia' not in meta_ra1

    # 5. registro.json conserva su propio 'estado' de entrega ('entregado') y guarda 'estado_dehu' aparte
    reg = auto.Registro(entorno.base)
    e_pn1 = reg.envio('PN1')
    assert e_pn1['estado'] == 'entregado'
    assert e_pn1['estado_dehu'] == 'ACEPTADA'
    assert e_pn1['csv_resguardo'] == 'CSV-LIVE-PN1'
    assert e_pn1['fecha_comparecencia'] == meta_pn1['fecha_comparecencia']
    assert e_pn1['fecha_ultimo_estado'] == meta_pn1['fecha_ultimo_estado']

    e_re1 = reg.envio('RE1')
    assert e_re1['estado'] == 'entregado'
    assert e_re1['estado_dehu'] == 'EXPIRADA'
    assert e_re1['fecha_ultimo_estado'] == '2026-11-21T00:00:00+01:00'
    assert 'fecha_comparecencia' not in e_re1

    # 6. Sin secretos en meta.json ni registro.json
    reg_raw = open(reg.ruta, encoding='utf-8').read()
    for secreto in (PFX_PASSWORD, GESTOR_PASSWORD):
        assert secreto not in reg_raw
        for blob in GestorFalso.recibidos.values():
            assert secreto.encode() not in blob


def test_pantalla_manual_preserva_metadata_en_pendientes_y_realizadas(tmp_path, monkeypatch, pfx_b64):
    """Tanto ejecutar_descarga_pendientes como ejecutar_descarga_realizadas preservan metadata."""
    monkeypatch.setattr(aplicacion, 'OUTPUTS_DIR', str(tmp_path))

    pend = _item('MP1', '2')
    real = {**_item('MR1', '2'), 'estado': 'RECHAZADA', 'csvResguardo': 'CSV-MR1'}
    dehu = DehuConMetadata(
        pendientes=[pend],
        realizadas=[real],
        xml_extra_por_id={
            'MP1': '<csvResguardo>CSV-MP1</csvResguardo><fechaComparecencia>2026-11-28T10:15:00+01:00</fechaComparecencia>',
            'MR1': '<fechaUltimoEstado>2026-11-22T12:00:00+01:00</fechaUltimoEstado>',
        },
    )
    monkeypatch.setattr(DEHuClient, '_soap_call', lambda self, url, accion, xml: dehu(url, accion, xml))
    cert_ctx = {'pfx_b64': pfx_b64, 'pfx_pwd': PFX_PASSWORD, 'nif': 'B00000000', 'nombre': 'PRUEBA SL'}

    aplicacion.ejecutar_descarga_pendientes([pend], cert_ctx)
    meta_pend = _leer_meta_de_ruta(os.path.join(str(tmp_path), 'dehu_descargas', 'MP1.zip'))
    assert meta_pend['estado'] == 'ACEPTADA'
    assert meta_pend['csv_resguardo'] == 'CSV-MP1'
    assert meta_pend['fecha_comparecencia'] == '2026-11-28T10:15:00+01:00'
    assert meta_pend['fecha_ultimo_estado'] == '2026-11-28T10:15:00+01:00'

    aplicacion.ejecutar_descarga_realizadas([real], cert_ctx)
    meta_real = _leer_meta_de_ruta(os.path.join(str(tmp_path), 'dehu_descargas', 'MR1.zip'))
    assert meta_real['estado'] == 'RECHAZADA'
    assert meta_real['fecha_ultimo_estado'] == '2026-11-22T12:00:00+01:00'
    assert meta_real['csv_resguardo'] == 'CSV-MR1'
    assert 'fecha_comparecencia' not in meta_real


def test_consulta_realizadas_extrae_campos_xml_adicionales(pfx_b64, monkeypatch):
    xml = (
        b'<r><codigoRespuesta>200</codigoRespuesta><descripcionRespuesta>OK</descripcionRespuesta>'
        b'<descripcionEstadoActual>EXPIRADA</descripcionEstadoActual>'
        b'<fechaUltimoEstado>2026-11-25T08:00:00+01:00</fechaUltimoEstado>'
        b'<csvResguardo>CSV-XML-1</csvResguardo>'
        b'<fechaComparecencia>2026-11-20T09:00:00+01:00</fechaComparecencia>'
        b'<nombre>doc.zip</nombre></r>'
    )
    monkeypatch.setattr(DEHuClient, '_soap_call', lambda self, u, a, x: Respuesta(xml))
    client = DEHuClient(DEHuConfig(pfx_base64=pfx_b64, key_password=PFX_PASSWORD, nif='B00000000', nombre='PRUEBA'))
    res = client.consulta_realizadas('ID1', 'ORG1', 'KC/1')
    assert res['estado'] == 'EXPIRADA'
    assert res['fecha_ultimo_estado'] == '2026-11-25T08:00:00+01:00'
    assert res['csv_resguardo'] == 'CSV-XML-1'
    assert res['fecha_comparecencia'] == '2026-11-20T09:00:00+01:00'


# ── Fix B: selectAllPend / selectAllReal respetan filtro Red.es / Otros ──


def test_select_all_pend_y_real_respetan_filtro_categoria(tmp_path):
    """Ejecuta el <script> real de templates/index.html en Node para verificar
    que #selectAllPend y #selectAllReal nunca marcan Otros cuando 'otros' está
    desmarcado, y que filtrar/buscar no deja selección ni contadores obsoletos."""
    node = shutil.which('node')
    if not node:
        pytest.skip('node no disponible para ejecutar el JS de templates/index.html')

    html_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'templates', 'index.html')
    html = open(html_path, encoding='utf-8').read()
    m = re.search(r'<script>(.*)</script>', html, re.DOTALL)
    assert m, 'No se encontró <script> en templates/index.html'
    script_src = m.group(1)

    harness = r"""
const assert = require('assert');
const fs = require('fs');
const scriptSrc = fs.readFileSync(process.argv[1], 'utf8');

class ClassList {
    constructor(initial = []) { this.set = new Set(initial); }
    add(c) { this.set.add(c); }
    remove(c) { this.set.delete(c); }
    contains(c) { return this.set.has(c); }
}

class Element {
    constructor(tag, attrs = {}) {
        this.tagName = tag.toUpperCase();
        this.id = attrs.id || '';
        this.value = attrs.value || '';
        this.type = attrs.type || '';
        this.checked = Boolean(attrs.checked);
        this.indeterminate = false;
        this.disabled = Boolean(attrs.disabled);
        this.dataset = Object.assign({}, attrs.dataset || {});
        this.classList = new ClassList(attrs.classes || []);
        this.style = {};
        this.textContent = '';
        this._innerHTML = '';
        this.children = [];
        this.parent = null;
        this.listeners = {};
    }
    addEventListener(ev, fn) {
        (this.listeners[ev] = this.listeners[ev] || []).push(fn);
    }
    dispatch(ev, extra = {}) {
        const event = Object.assign({ target: this, preventDefault() {} }, extra);
        for (const fn of (this.listeners[ev] || [])) fn.call(this, event);
        if (this.parent) {
            for (const fn of (this.parent.listeners[ev] || [])) fn.call(this.parent, event);
        }
    }
    closest(sel) {
        let cur = this;
        while (cur) {
            if (sel === 'tr' && cur.tagName === 'TR') return cur;
            cur = cur.parent;
        }
        return null;
    }
    set innerHTML(val) {
        this._innerHTML = val;
        this.children = [];
        const trRe = /<tr\s+data-redes="([01])">([\s\S]*?)<\/tr>/g;
        let m;
        while ((m = trRe.exec(val)) !== null) {
            const tr = new Element('tr', { dataset: { redes: m[1] } });
            tr.parent = this;
            const cbMatch = m[2].match(/class="([^"]+)"\s+data-ident="([^"]+)"/);
            if (cbMatch) {
                const cb = new Element('input', {
                    type: 'checkbox',
                    classes: cbMatch[1].split(/\s+/),
                    dataset: { ident: cbMatch[2] },
                });
                cb.parent = tr;
                tr.children.push(cb);
            }
            this.children.push(tr);
        }
    }
    get innerHTML() { return this._innerHTML; }
}

const byId = {};
function mk(id, tag = 'div', attrs = {}) {
    const el = new Element(tag, Object.assign({ id }, attrs));
    byId[id] = el;
    return el;
}

for (const id of [
    'loadingText', 'loadingOverlay', 'modalBackdrop', 'modalIcon', 'modalTitle', 'modalMsg', 'modalBtns',
    'fechaDesdePend', 'fechaHastaPend', 'fechaDesdeReal', 'fechaHastaReal',
    'btnRefreshPend', 'counterPend', 'bodyPend', 'searchPend', 'filterTipoPend', 'catSelectorPend',
    'selectedCountPend', 'btnDescargarPend', 'limitWarningPend', 'selectAllPend',
    'btnRefreshReal', 'counterReal', 'bodyReal', 'searchReal', 'filterTipoReal', 'catSelectorReal',
    'selectedCountReal', 'btnDescargarReal', 'limitWarningReal', 'selectAllReal',
    'warning30Real', 'autoEstado', 'autoAcceso', 'btnSubir', 'autoVersion',
    'accesoDestino', 'accesoUsuario', 'accesoPassword', 'accesoVer', 'accesoAviso', 'accesoBackdrop',
    'btnAcceso', 'accesoCancelar', 'accesoGuardar', 'btnPaquete', 'btnAuto',
    'progressPanel', 'downloadBanner', 'logArea', 'progressBar', 'progressText', 'downloadSummary',
]) {
    mk(id, id.startsWith('selectAll') ? 'input' : 'div');
}

const catPend = [
    new Element('input', { type: 'checkbox', classes: ['cb-cat-pend'], value: 'redes', checked: true }),
    new Element('input', { type: 'checkbox', classes: ['cb-cat-pend'], value: 'otros', checked: false }),
];
const catReal = [
    new Element('input', { type: 'checkbox', classes: ['cb-cat-real'], value: 'redes', checked: true }),
    new Element('input', { type: 'checkbox', classes: ['cb-cat-real'], value: 'otros', checked: false }),
];

function rowCheckboxes(bodyId) {
    return byId[bodyId].children.flatMap(tr => tr.children);
}

global.document = {
    getElementById(id) { return byId[id] || mk(id); },
    querySelectorAll(sel) {
        if (sel === '.tab' || sel === '.tab-content') return [];
        if (sel === '.cb-cat-pend') return catPend;
        if (sel === '.cb-cat-pend:checked') return catPend.filter(c => c.checked);
        if (sel === '.cb-cat-real') return catReal;
        if (sel === '.cb-cat-real:checked') return catReal.filter(c => c.checked);
        if (sel === '.cb-pend') return rowCheckboxes('bodyPend');
        if (sel === '.cb-pend:checked') return rowCheckboxes('bodyPend').filter(c => c.checked);
        if (sel === '.cb-real') return rowCheckboxes('bodyReal');
        if (sel === '.cb-real:checked') return rowCheckboxes('bodyReal').filter(c => c.checked);
        return [];
    },
};
global.window = { location: { href: '' } };

const sampleItems = [
    { identificador: 'R1', concepto: 'KC/001 - Req', tipoEnvio: '2', organismoEmisor_codigoOrganismo: 'EA0044367', organismoEmisor_nombreOrganismo: 'Red.es', fechaPuestaDisposicion: '2026-11-10T09:00:00', estado: 'ACEPTADA' },
    { identificador: 'R2', concepto: 'KC/002 - Com', tipoEnvio: '1', organismoEmisor_codigoOrganismo: 'EA0044367', organismoEmisor_nombreOrganismo: 'Red.es', fechaPuestaDisposicion: '2026-11-11T09:00:00', estado: 'LEIDA' },
    { identificador: 'A1', concepto: 'AEAT - IVA', tipoEnvio: '2', organismoEmisor_codigoOrganismo: 'EA0028512', organismoEmisor_nombreOrganismo: 'Agencia Tributaria', fechaPuestaDisposicion: '2026-11-12T09:00:00', estado: 'EXPIRADA' },
];

global.fetch = async (url) => {
    if (url.startsWith('/api/dehu/pendientes')) return { json: async () => ({ exito: true, items: sampleItems }) };
    if (url.startsWith('/api/dehu/realizadas')) return { json: async () => ({ exito: true, items: sampleItems }) };
    if (url === '/api/auto/estado') return { json: async () => ({ acceso_listo: false, quedan_por_subir: 0, destino: '', version: 'test' }) };
    return { json: async () => ({ procesando: false }) };
};

eval(scriptSrc);

(async () => {
    // 1. Pendientes: cargar datos (Red.es marcado, Otros desmarcado)
    await byId.btnRefreshPend.listeners.click[0]();
    let checkedIds = document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident);
    assert.deepStrictEqual(checkedIds, ['R1', 'R2'], 'Primera carga solo debe marcar Red.es');
    assert.strictEqual(byId.selectAllPend.checked, true);

    // Desmarcar todo y volver a marcar #selectAllPend: NO debe marcar AEAT (A1)!
    byId.selectAllPend.checked = false;
    byId.selectAllPend.dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident), []);
    assert.strictEqual(byId.selectedCountPend.textContent, 0);
    assert.strictEqual(byId.btnDescargarPend.disabled, true);

    byId.selectAllPend.checked = true;
    byId.selectAllPend.dispatch('change');
    checkedIds = document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident);
    assert.deepStrictEqual(checkedIds, ['R1', 'R2'], '#selectAllPend debe respetar filtro Red.es y NO marcar AEAT');
    assert.strictEqual(byId.selectedCountPend.textContent, 2);

    // Si el usuario activa también Otros y marca #selectAllPend, se marcan todos (Red.es + Otros)
    catPend[1].checked = true;
    catPend[1].dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident), ['R1', 'R2', 'A1']);
    catPend[1].checked = false;
    catPend[1].dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident), ['R1', 'R2']);

    // Si el usuario desmarca ambas categorías y pulsa #selectAllPend: 0 seleccionadas
    catPend[0].checked = false;
    catPend[0].dispatch('change');
    byId.selectAllPend.checked = true;
    byId.selectAllPend.dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident), []);
    assert.strictEqual(byId.selectAllPend.checked, false);
    catPend[0].checked = true;
    catPend[0].dispatch('change');

    // Cambiar filtro de tipo limpia selección y #selectAllPend; pulsar #selectAllPend solo marca Red.es del tipo filtrado
    byId.filterTipoPend.value = '2';
    byId.filterTipoPend.dispatch('change');
    assert.strictEqual(byId.selectedCountPend.textContent, 0);
    assert.strictEqual(byId.selectAllPend.checked, false);
    assert.strictEqual(byId.btnDescargarPend.disabled, true);
    byId.selectAllPend.checked = true;
    byId.selectAllPend.dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-pend:checked').map(c => c.dataset.ident), ['R1']);

    // Búsqueda sin coincidencias resetea contador a 0 y deshabilita botón
    byId.searchPend.value = 'NO-EXISTE-XXX';
    byId.searchPend.dispatch('input');
    assert.strictEqual(byId.selectedCountPend.textContent, 0);
    assert.strictEqual(byId.btnDescargarPend.disabled, true);
    assert.strictEqual(byId.selectAllPend.checked, false);

    // 2. Realizadas: mismo comportamiento en #selectAllReal
    await byId.btnRefreshReal.listeners.click[0]();
    assert.deepStrictEqual(document.querySelectorAll('.cb-real:checked').map(c => c.dataset.ident), ['R1', 'R2']);
    byId.selectAllReal.checked = false;
    byId.selectAllReal.dispatch('change');
    byId.selectAllReal.checked = true;
    byId.selectAllReal.dispatch('change');
    assert.deepStrictEqual(document.querySelectorAll('.cb-real:checked').map(c => c.dataset.ident), ['R1', 'R2'],
        '#selectAllReal debe respetar filtro Red.es y NO marcar AEAT');

    byId.searchReal.value = 'NO-EXISTE-XXX';
    byId.searchReal.dispatch('input');
    assert.strictEqual(byId.selectedCountReal.textContent, 0);
    assert.strictEqual(byId.btnDescargarReal.disabled, true);
    assert.strictEqual(byId.selectAllReal.checked, false);

    console.log('OK');
})().catch(err => { console.error(err); process.exit(1); });
"""

    script_tmp = tmp_path / 'index_script.js'
    script_tmp.write_text(script_src, encoding='utf-8')
    res = subprocess.run([node, '-e', harness, str(script_tmp)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f'Node fallo:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}'
    assert 'OK' in res.stdout
