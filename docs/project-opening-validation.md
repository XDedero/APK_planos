# Apertura de proyectos — 19 de noviembre de 2026

Esta etapa valida la vista local en `http://127.0.0.1:8766`. No se ha recompilado la APK con estos cambios.

## Cambios

- El lector Python interpreta el contenedor que escribe la PWA dentro de `customXml/reloncavi-project.xml` y devuelve su manifiesto interno.
- Antes de importar, verifica la identidad del proyecto y los SHA-256 del PDF y del contenido del XLSX con el mismo algoritmo de la PWA. El Excel se conserva byte por byte.
- La API móvil incorpora una lectura autorizada de metadatos para los pares antiguos que no contienen configuración embebida. No requiere migrar tablas.
- El adaptador entrega un `Blob` al visor PDF, igual que el flujo de la PWA.
- Se mantienen las referencias de botones a hojas, descripciones, categorías, sectores, áreas y configuración visual. Reabrir una revisión ya validada utiliza su copia local.
- La sesión personal se renueva si expira durante una lectura. No se empaquetan credenciales privadas de Drive ni PostgreSQL.
- Los errores de validación, permisos y documentos inexistentes conservan sus códigos 400, 403 y 404.

## Evidencia

- `tests/project_opening_smoke.py`: usa el escritor original de la PWA con datos ficticios; comprueba integridad del par PDF/XLSX, hojas y botones, sectores, categorías, descripciones, reapertura y permisos de espectador y trabajador sin asignación.
- `tests/upstream_engine_tests.py`: 111 pruebas correctas sobre la copia del motor.
- `tests/preview_project_opening_check.py`: comprobación con la sesión normal de la vista previa, sin editar ni publicar documentos.
  - Sistema de gestion de proyecto (2).pdf: 1 botón, 1 sector, hoja Controladores.
  - MOTORES VTI 10-09-2026.pdf: 2 botones, 1 sector, hojas Motores 1 y Motores 2.
  - PDF dibujados, todas las fichas asociadas abiertas y cero excepciones de JavaScript.

Las comprobaciones de esta primera etapa solo descargaron y crearon copias privadas en el dispositivo. La publicación todavía no estaba habilitada en esa etapa.

## Actualización del 23 de noviembre de 2026: guardado y eliminación de PDF

- Se habilitó el protocolo 2 para guardar el PDF y su XLSX en los destinos de la empresa, con la misma configuración embebida que interpreta la PWA.
- Las actualizaciones conservan ambos identificadores de Drive. Supabase registra hojas, botones y referencias en una transacción, después de verificar los archivos.
- La revisión compartida compara los identificadores y las sumas de contenido; no considera un cambio de contenido las revisiones internas de metadatos de Drive.
- La cola del dispositivo inicia y reintenta el envío automáticamente, sin mantener bloqueado el motor de la interfaz durante la transferencia. Cada tarea conserva su cuenta y su base local aunque cambie la sesión.
- Las interrupciones consultan el bloque confirmado y reanudan la misma operación. Un guardado posterior espera la confirmación del anterior.
- La eliminación confirmada mueve el par a la papelera de Drive y retira sus referencias. Si falla el registro en Supabase, se intenta restaurar el par. Las copias locales se retiran tras recibir la confirmación.
- Validación real: se creó, actualizó y eliminó un proyecto temporal, conservando sus identificadores, botones y sector. El lector original de la PWA aceptó el XLSX publicado.
- Se retiraron los proyectos temporales de prueba. El guardado real pendiente de MOTORES VTI quedó confirmado, sin errores y con progreso 100 %.
- Pruebas: 111 del motor, 6 del protocolo del servidor, apertura de proyectos y guardado/reintento/aislamiento de cuenta/eliminación en la copia local.

Esta actualización valida los proyectos PDF y sus Excel asociados en la vista local. No se ha recompilado la APK con estos cambios. El envío de catálogos independientes y de proyectos DXF requiere su propia validación posterior.
