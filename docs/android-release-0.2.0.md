# Planos Local 0.2.0 para Android

El APK firmado se genera en `dist/PlanosLocal-0.2.0-arm64.apk`. La aplicación usa la misma identidad de paquete y firma de 0.1.1. La versión se compila con el JDK, el SDK de Android y Gradle Wrapper del proyecto.

## Funciones de esta revisión

- Interfaz y motor actualizados desde la PWA. El contenido se sirve desde el origen interno de WebView. Una vez iniciada una sesión válida, se puede trabajar con las copias locales sin Internet.
- PDF, Excel, botones y sectores usan el motor del teléfono. Guardar conserva el trabajo local mientras se confirma la publicación. El guardado de un PDF publicado reutiliza el archivo original en Drive.
- Inicio por RUT, alta de usuarios por el administrador general, cambio de contraseña y delegación de edición de PDF compartidos.
- Bandeja de avisos, informes con hasta tres imágenes, borradores de informes en la cola, consulta de evidencia por los supervisores asignados y decisiones sincronizadas. Android consulta el buzón al abrir la aplicación y mediante WorkManager cuando el sistema lo permite.
- Lectura del catálogo publicado de piezas de cada empresa. Los cambios locales al catálogo quedan pendientes de sincronización compartida.

## Servicios y comprobaciones

La compilación usa la función `mobile-api-v2` de Supabase. Esta consulta la base compartida y accede al Drive privado de la empresa. La interfaz, los borradores y el visor se ejecutan localmente. El APK se inspecciona antes de copiarlo a `dist` para verificar la firma, el host configurado y la ausencia de URLs de Render.

Se probaron el motor local, la cola de publicación y las operaciones del buzón en una base PostgreSQL aislada con evidencia de prueba y dos empresas. Supabase respondió al control de salud y exigió autorización para devolver el buzón.

## Pendiente de validación

- Instalación y notificaciones en un Android físico. Android decide cuándo ejecuta la consulta periódica.
- Compatibilidad íntegra con dispositivos de páginas de memoria de 16 KB. El informe de compilación identifica la biblioteca nativa de fuentes pendiente.
- Intercambio completo con la PWA de cambios simultáneos, escritura del catálogo, DXF y mantenciones configuradas en planos nuevos publicados primero desde Android. La revisión autenticada con datos de producción requiere una sesión vigente.
