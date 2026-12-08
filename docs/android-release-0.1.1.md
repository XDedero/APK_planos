# Planos Local 0.1.1 para Android

La APK firmada está en `dist/PlanosLocal-0.1.1-arm64.apk`. Corresponde al identificador `cl.planos.local`, código de versión 2, Android 8 o posterior y procesador ARM de 64 bits. Pesa 56,2 MiB. La huella SHA-256 y el resultado de las comprobaciones del paquete están en `dist/build-report.json`.

## Instalar o actualizar

1. Copia el archivo APK al teléfono y ábrelo desde el gestor de archivos de Android.
2. Si Android lo solicita, autoriza al gestor a instalar la APK y vuelve al instalador.
3. Desde la versión 0.1.0 de este mismo proyecto, instala como actualización. La firma coincide y el código de versión aumenta. Conserva instalada la versión anterior durante la actualización para que Android mantenga los datos privados de la app.
4. Abre Planos e inicia sesión con tu cuenta habitual. El primer acceso y la descarga inicial de un proyecto requieren Internet.

## Flujo comprobado

- Los recursos de la interfaz y el motor Django se empaquetan en Android. Los borradores, copias y operaciones pendientes se guardan en el dispositivo.
- El motor se conecta a la API móvil de Supabase. Esta identifica la empresa y realiza las operaciones autorizadas con su Google Drive.
- En la vista previa y el motor local se verificaron sesión, listado y descarga de PDF y Excel. El tráfico observado de la interfaz fue al puerto local y el del motor a Supabase. En el paquete nuevo se verificó la misma configuración y no se encontraron referencias a Render.
- La prueba de publicación real creó y editó un proyecto temporal. El primer guardado subió el PDF y el Excel. La edición envió cero bytes del PDF y conservó su ID y contenido. El proyecto temporal se retiró al concluir.
- Pasaron 111 pruebas del motor y una comprobación de apertura que conservó hojas, botones, sectores y descripciones. La firma coincide con la de 0.1.0.

## Alcance

La versión cubre el flujo de proyectos PDF con Excel asociado. La sincronización de proyectos DXF y catálogos independientes, la coordinación de escrituras simultáneas entre Android y la PWA y las pruebas de carga siguen pendientes.

La instalación y la actualización en un teléfono siguen por verificar. Durante la compilación no había un teléfono conectado y el emulador en modo software quedó sin completar el arranque.

El APK está alineado a 16 KB, pero una biblioteca interna de fuentes (`libfreetype.so`) conserva segmentos sin esa alineación. Se requiere validar el funcionamiento en un teléfono con páginas de memoria de 16 KB.

## Recompilar

Desde la carpeta `ProyectoAndroidLocal`:

```bat
python tools\build_apk.py
```

El script usa el SDK, el JDK y el Gradle Wrapper configurados en el equipo, firma con la clave del proyecto y verifica el paquete antes de copiarlo a `dist`.
