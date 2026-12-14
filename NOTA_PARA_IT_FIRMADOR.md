# Nota para revisión de IT de QEV — Sección «Firmar KC_08»

Rama `feat/firmador-kc08` (sobre `main`, que ya incluye las dos versiones revisadas anteriormente). Este documento resume **únicamente** lo que añade la nueva sección de firma de ampliaciones `KC_08` en red.es.

## Qué cambia

1. **Nueva sección «Firmar KC_08» en la cabecera** (`templates/index.html`):
   - Selector superior con dos vistas separadas: **Notificaciones DEHÚ** (idéntica a la versión actual) y **Firmar KC_08** (panel en dos columnas).
   - Utiliza el mismo certificado `.pfx` ya cargado en memoria al iniciar sesión (no pide nada nuevo ni guarda el certificado en disco).
2. **Sin botón «firmar todo» — lista explícita y confirmación humana obligatoria** (`firmador_kc08.py`, `app.py`):
   - La persona pega los códigos `KC/00000xxxxx` (desde Teams o Excel) y pulsa **«Comprobar lista en red.es (solo lectura)»**.
   - El programa consulta el listado `KC_08` de red.es, ignora cualquier borrador que no esté en la lista pegada y clasifica cada acuerdo:
     - **Listo**: único borrador en `Pendiente firma` o `Pendiente enviar` creado hace ≤ 48 h (marcado).
     - **Listo (antiguo > 48 h)**: marcado en ámbar y **desmarcado por defecto**.
     - **Ya enviado**: se salta automáticamente.
     - **Bloqueado (2+ pendientes)**: no adivina cuál firmar; exige indicar el ID exacto de red.es junto al acuerdo (ej. `KC/0000027011 (3770215)`).
     - **No encontrado**: se avisa sin tocar nada.
   - Para empezar a firmar hace falta marcar la casilla de confirmación explícita. El servidor rechaza cualquier petición sin comprobación previa, sin confirmación o con acuerdos fuera de la lista comprobada.
3. **Firma secuencial, relectura y parada en vivo**:
   - Firma uno a uno con Cl@ve (`#clave_sign_form` → pasarela Cl@ve → «Enviar»), nunca reintenta automáticamente una escritura, y tras cada acuerdo relee el listado `KC_08` para confirmar el estado «Enviado».
   - Botón **«Detener tras la actual»** para parar limpiamente en cualquier momento sin cortar una petición a medias.
   - Botón **«Exportar comprobación CSV»** tras comprobar la lista (antes de firmar), botón **«Descargar resultado CSV»** al acabar el lote y enlace **«Exportar diagnóstico (ZIP)»** con trazas y capturas saneadas (sin certificados, contraseñas ni tokens) para depuración si algo falla.
   - Mientras dura un lote, evita la suspensión automática de Windows (`SetThreadExecutionState`), restaurándola al acabar.

## Qué sale del ordenador y qué NO cambia

- **La sección «Firmar KC_08» solo conecta con tres hosts HTTPS fijos**:
  - `portal.gestion.sedepkd.red.gob.es`
  - `pasarela.clave.gob.es`
  - `pasarela-ident.clave.gob.es`
- **Nunca envía nada a AiKit ni a ningún otro destino.** `firmador_kc08.py` no importa `auto.py`, `dehu_client.py` ni `GESTOR_URL`, y comprueba la lista cerrada de hosts en cada petición y en cada redirección HTTP `3xx` (`exigir_host_permitido`).
- **Sin dependencias nuevas**: `requirements.txt` no cambia (`Flask`, `requests`, `lxml`, `cryptography`).
- **Sin cambios en DEHÚ**: `dehu_client.py`, `auth.py`, `auto.py` y `descarga.py` no se modifican.

## Qué se guarda en el ordenador

- `outputs/firmador/firmas.jsonl`: una línea JSON por intento de firma (fecha, número de acuerdo, ID de red.es, estado, motivo y nombre del firmante). **Nunca** guarda el certificado, la contraseña ni tokens CSRF/SAML.
- `outputs/firmador/diagnostico.log` y `outputs/firmador/capturas/*.html` (hasta 10 últimas capturas de error): trazas HTTP y páginas de error saneadas antes de escribirse en disco (todos los campos sensibles `OWASP-CSRFTOKEN`, `SAML*`, `data`, contraseñas y tokens en URL se sustituyen por `***TAPADO***`). El enlace «Exportar diagnóstico (ZIP)» empaqueta únicamente esos ficheros y los últimos CSVs en local, sin enviar nada a ningún servidor.
- El certificado `.pfx` se escribe temporalmente en formato PEM dentro de un directorio temporal del sistema (`qev-kc08-*`, permisos `0600`) únicamente durante la llamada a red.es y se borra al cerrarse el contexto `with` (`ClienteRedesKC08.close`).

## Cómo comprobar cada afirmación en el código

| Afirmación | Dónde |
|---|---|
| Solo permite conexiones HTTPS a los 3 hosts de red.es y Cl@ve (incluidas redirecciones 3xx) | `firmador_kc08.py`: `HOSTS_PERMITIDOS`, `exigir_host_permitido`, `_request_seguro`; pruebas `test_exigir_host_permitido_*` y `test_redireccion_a_host_ajeno_se_bloquea_antes_de_salir` |
| El módulo del firmador no importa `auto.py` ni referencia el gestor de AiKit | `tests/test_firmador_kc08.py`: `test_modulo_firmador_no_importa_auto_ni_referencia_gestor` |
| No se puede firmar sin comprobar antes, sin confirmación explícita o fuera de la lista pegada | `app.py`: `firmador_comprobar`, `firmador_iniciar`; prueba `test_rutas_flask_exigen_confirmacion_y_comprobacion_previa` |
| Dos borradores del mismo acuerdo se bloquean; borradores > 48 h salen desmarcados | `firmador_kc08.py`: `clasificar_comprobacion`; prueba `test_clasificar_comprobacion_todos_los_casos_y_fuera_de_lista` |
| Una página sin la firma Cl@ve esperada falla cerrada sin enviar nada | `firmador_kc08.py`: `formulario_firma_con_clave`; prueba `test_ficha_sin_clave_o_accion_sospechosa_falla_cerrada_sin_escribir` |
| El registro local y el ZIP de diagnóstico no guardan contraseñas, `.pfx`, `auto_config.json` ni tokens CSRF/SAML | `firmador_kc08.py`: `registrar_evento_firma`, `sanear_html_para_diagnostico`, `generar_zip_diagnostico`; pruebas `test_lote_detener_no_toca_los_restantes_ni_guarda_secretos` y `test_diagnostico_sanea_html_de_error_y_tapa_secretos` |

## Pruebas y validación inicial

- `python -m pytest tests -q`: **78 pruebas en verde sin red** (las 59 existentes del descargador DEHÚ + 19 nuevas del firmador `KC_08`).
- **Primera prueba real recomendada**: antes de firmar un lote grande, probar con **1 solo acuerdo** `KC_08` real mirando el resultado en pantalla para confirmar que la ficha `Pendiente firma` bajo el certificado de QEV sigue exactamente el mismo flujo Cl@ve que las ampliaciones ya validadas en red.es.
