"""
Piezas comunes de descarga: las usan la pantalla manual (app.py) y la pasada
«todo lo de Red.es» (auto.py). No hacen ninguna llamada de red por sí mismas:
reciben el cliente DEHÚ ya creado.
"""

import datetime
import json
import os
import re
import zipfile

# Organismo emisor Red.es en DEHÚ. Es la misma regla que marcaba las filas
# «Red.es» en la pantalla (templates/index.html, isRedEs).
CODIGO_RED_ES = 'EA0044367'

_NO_VALIDOS_EN_NOMBRE = '/\\:*?"<>|'


def es_red_es(item: dict) -> bool:
    """True si el envío lo emite Red.es."""
    codigo = item.get('organismoEmisor_codigoOrganismo') or ''
    nombre = (item.get('organismoEmisor_nombreOrganismo') or '').lower()
    return codigo == CODIGO_RED_ES or 'red.es' in nombre


def _texto_limpio(valor) -> str | None:
    if valor is None:
        return None
    texto = str(valor).strip()
    return texto or None


def construir_meta(notif: dict, result: dict | None = None, via: str | None = None) -> dict:
    """Metadata DEHÚ del envío (listado + cierre/comparecencia de la respuesta).

    Solo incluye datos del sobre DEHÚ (nunca credenciales ni certificados).
    Cuando `via == 'pendiente'` y `result` tiene `codigo == '200'` (PeticionAcceso
    en vivo), registra el estado resultante (`LEIDA` para comunicaciones tipo 1,
    `ACEPTADA` para notificaciones) y el sello UTC de la comparecencia (solo para
    notificaciones, ya que abrir una comunicación no es comparecencia legal).
    En `realizada` nunca inventa `fecha_comparecencia`: solo conserva lo que DEHÚ
    devuelva explícitamente.
    """
    res = result or {}
    meta = {
        'identificador': notif.get('identificador', ''),
        'codigoOrigen': notif.get('codigoOrigen', ''),
        'concepto': notif.get('concepto', ''),
        'fechaPuestaDisposicion': notif.get('fechaPuestaDisposicion', ''),
    }
    for opt_key in ('tipoEnvio', 'organismoEmisor_codigoOrganismo', 'organismoEmisor_nombreOrganismo'):
        val = notif.get(opt_key)
        if val:
            meta[opt_key] = val

    es_acceso_en_vivo = via == 'pendiente' and str(res.get('codigo') or '') == '200'
    es_comunicacion = str(notif.get('tipoEnvio') or '').strip() == '1'
    ahora_utc = (
        datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
        if es_acceso_en_vivo else None
    )

    estado = (
        _texto_limpio(res.get('estado'))
        or _texto_limpio(notif.get('estado'))
        or _texto_limpio(notif.get('descripcionEstadoActual'))
        or _texto_limpio(notif.get('tipoAcceso'))
    )
    if not estado and es_acceso_en_vivo:
        estado = 'LEIDA' if es_comunicacion else 'ACEPTADA'
    if estado:
        meta['estado'] = estado.upper()

    fecha_comparecencia = (
        _texto_limpio(res.get('fecha_comparecencia'))
        or _texto_limpio(notif.get('fechaComparecencia'))
        or _texto_limpio(notif.get('fecha_comparecencia'))
    )
    if not fecha_comparecencia and es_acceso_en_vivo and not es_comunicacion:
        fecha_comparecencia = ahora_utc
    if fecha_comparecencia:
        meta['fecha_comparecencia'] = fecha_comparecencia

    fecha_ultimo_estado = (
        _texto_limpio(res.get('fecha_ultimo_estado'))
        or _texto_limpio(notif.get('fechaUltimoEstado'))
        or _texto_limpio(notif.get('fecha_ultimo_estado'))
    )
    if not fecha_ultimo_estado and es_acceso_en_vivo:
        fecha_ultimo_estado = fecha_comparecencia or ahora_utc
    if fecha_ultimo_estado:
        meta['fecha_ultimo_estado'] = fecha_ultimo_estado

    csv_resguardo = (
        _texto_limpio(res.get('csv_resguardo'))
        or _texto_limpio(notif.get('csvResguardo'))
        or _texto_limpio(notif.get('csv_resguardo'))
    )
    if csv_resguardo:
        meta['csv_resguardo'] = csv_resguardo

    return meta


def anadir_meta_a_zip(zip_path: str, meta: dict, log) -> None:
    """Añade meta.json a la raíz de un ZIP existente sin recomprimir el resto.

    Idempotente: si el ZIP ya trae meta.json no se duplica. Si no se puede
    añadir (ZIP corrupto, permisos, disco) se avisa y se sigue: el documento ya
    está escrito y meta.json es una mejora, no un requisito.
    """
    if not os.path.isfile(zip_path):
        return
    try:
        with zipfile.ZipFile(zip_path, 'a', zipfile.ZIP_DEFLATED) as zf:
            if 'meta.json' in zf.namelist():
                return
            zf.writestr('meta.json', json.dumps(meta, ensure_ascii=False, indent=2).encode('utf-8'))
        log(f'[OK] meta.json añadido a {os.path.basename(zip_path)}')
    except Exception as e:
        log(f'[WARN] No se pudo añadir meta a {os.path.basename(zip_path)}: {e}')


def aceptar_con_reintento(client, notif: dict, log):
    """PeticionAcceso de un envío pendiente. Devuelve (resultado, concepto usado).

    Si DEHÚ responde 4204 (el concepto no coincide), vuelve a listar y prueba
    una vez con el concepto tal como viene en el XML.
    """
    ident = notif.get('identificador', '')
    origen = notif.get('codigoOrigen', '')
    concepto = notif.get('concepto', '')

    result = client.peticion_acceso(identificador=ident, codigo_origen=origen, concepto=concepto)

    xml_raw = result.get('xml_raw', b'')
    fault_text = xml_raw.decode('utf-8', errors='ignore') if isinstance(xml_raw, bytes) else str(xml_raw)
    if '4204' not in fault_text:
        return result, concepto

    log('[WARN] Error 4204 (concepto no coincide). Reintentando con concepto fresco...')
    try:
        raw_xml = client.localiza_pendientes().get('xml_raw', b'')
        raw_xml_str = raw_xml.decode('utf-8', errors='ignore') if isinstance(raw_xml, bytes) else str(raw_xml)
        item_match = re.search(
            rf'<[^>]*item[^>]*>.*?{re.escape(ident)}.*?</[^>]*item[^>]*>', raw_xml_str, re.DOTALL)
        if item_match:
            concepto_match = re.search(
                r'<[^>]*concepto[^>]*>(.*?)</[^>]*concepto[^>]*>', item_match.group(0), re.DOTALL)
            if concepto_match and concepto_match.group(1) != concepto:
                log('[INFO] Probando concepto del XML raw...')
                result = client.peticion_acceso(
                    identificador=ident, codigo_origen=origen, concepto=concepto_match.group(1))
                if result.get('codigo') == '200':
                    log('[OK] Retry exitoso con concepto fresco')
                    concepto = concepto_match.group(1)
    except Exception as e_retry:
        log(f'[WARN] Error en retry 4204: {e_retry}')
    return result, concepto


def guardar_documento(
    result: dict,
    notif: dict,
    concepto: str,
    destino: str,
    log,
    via: str | None = None,
    meta: dict | None = None,
) -> list:
    """Escribe en `destino` el documento que devolvió DEHÚ, con su meta.json.

    Si el documento es un ZIP contenedor de otros ZIP, se extraen y cada uno
    lleva su meta.json. Devuelve las rutas de los ficheros que quedan en disco.
    """
    ident = notif.get('identificador', '')
    doc_name = result.get('documento_nombre') or f'{ident}_documento.zip'
    for c in _NO_VALIDOS_EN_NOMBRE:
        doc_name = doc_name.replace(c, '_')
    doc_path = os.path.join(destino, doc_name)
    with open(doc_path, 'wb') as f:
        f.write(result['documento_bytes'])
    log(f'[OK] [{ident}] Descargado: {doc_name} ({len(result["documento_bytes"]):,} bytes)')

    meta_final = dict(meta) if meta is not None else construir_meta(notif, result=result, via=via)
    meta_final['concepto'] = concepto

    if not doc_name.endswith('.zip'):
        return [doc_path]
    try:
        with zipfile.ZipFile(doc_path, 'r') as zf:
            inner_files = zf.namelist()
            if any(inner_f.endswith('.zip') for inner_f in inner_files):
                zf.extractall(destino)
            else:
                inner_files = None
    except zipfile.BadZipFile:
        log(f'[WARN] {doc_name} no es un ZIP válido, se mantiene como está')
        return [doc_path]

    if inner_files is None:
        anadir_meta_a_zip(doc_path, meta_final, log)
        return [doc_path]

    os.remove(doc_path)
    log(f'[INFO] Extraídos {len(inner_files)} ficheros del ZIP contenedor')
    rutas = []
    for inner_f in inner_files:
        ruta = os.path.join(destino, inner_f)
        if inner_f.endswith('.zip'):
            anadir_meta_a_zip(ruta, meta_final, log)
        if os.path.isfile(ruta):
            rutas.append(ruta)
    return rutas
