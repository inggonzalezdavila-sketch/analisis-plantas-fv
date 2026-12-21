# Análisis de Plantas FV

MVP local para analizar exportaciones XLSX de inversores fotovoltaicos. Consolida plantas, estima generación desde el contador acumulado, muestra producción diaria y prioriza alertas operativas.

## Ejecutar

Haga doble clic en `Iniciar_Monitor_FV.bat`. Se abrirá la aplicación en el navegador con la dirección correcta: `http://127.0.0.1:8000`.

También puede iniciarla en PowerShell, desde esta carpeta:

```powershell
& 'C:\Users\USER\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' app.py
```

Abra `http://127.0.0.1:8000` y use **Cargar archivos XLSX** para seleccionar el período que desea analizar. La carga sustituye el lote anterior, así que si necesita comparar dos plantas debe seleccionar ambos archivos en la misma operación. **Limpiar datos** elimina el lote activo y deja el tablero vacío.

## Alcance del primer MVP

- Lectura de exportaciones con dimensión interna incorrecta (un caso habitual en reportes de fabricantes).
- Producción estimada por diferencia del contador acumulado, planta e inversor.
- Curva diaria comparativa, huecos de telemetría y alertas de temperatura o desbalance de potencia.
- Acciones sugeridas para cada alerta.

La conexión directa a la plataforma de la planta será una siguiente fase. Requerirá confirmar fabricante/plataforma, método de autenticación y autorización de acceso.

## Publicar en internet

La aplicación se puede publicar como servicio web con Render y un repositorio privado en GitHub. No use GitHub Pages: esta aplicación ejecuta Python y recibe archivos XLSX.

1. Cree un repositorio privado vacío en GitHub, por ejemplo `analisis-plantas-fv`.
2. Suba este proyecto al repositorio. El archivo `.gitignore` evita que se suban los reportes XLSX y la configuración local.
3. En Render, cree un servicio web y conecte el repositorio. Render detectará `render.yaml`.
4. Tras el primer despliegue, Render entregará una URL pública `https://...onrender.com`.

El almacenamiento de archivos de un plan básico puede ser temporal. Para operación real, agregue inicio de sesión y almacenamiento persistente antes de cargar reportes de clientes o de producción.

## Seguridad y usuarios

En Render, la autenticación está activada por defecto. Antes del primer despliegue protegido, cree estas variables en **Environment** como secretos; no las escriba en GitHub ni las comparta:

- `AUTH_REQUIRED`: `true`
- `APP_SESSION_SECRET`: una cadena aleatoria larga (mínimo 32 caracteres).
- `APP_USERS_JSON`: usuarios y roles permitidos. Ejemplo de estructura, sustituyendo los valores de ejemplo por contraseñas propias:

```json
{"admin":{"password":"cambia-esta-contraseña-larga","role":"admin"},"tecnico":{"password":"otra-contraseña-larga","role":"technician"}}
```

Roles disponibles: `admin` puede consultar, cargar y limpiar datos; `technician` puede consultar y cargar; `viewer` solo puede consultar. Cambiar `APP_SESSION_SECRET` cierra todas las sesiones activas. La integración futura con fabricantes deberá usar credenciales de API de solo lectura almacenadas también como secretos de Render.

## Conexión FusionSolar de solo lectura

Para conectar FusionSolar, cree una cuenta **northbound API** separada, limitada a las plantas necesarias y con solo **Interfaces API básicas**. En Render agregue como variables de entorno secretas `FUSIONSOLAR_BASE_URL`, `FUSIONSOLAR_USERNAME` y `FUSIONSOLAR_SYSTEM_CODE`. La aplicación nunca envía estas claves al navegador ni las registra en los logs. Por ahora, la conexión solo lista las plantas autorizadas: no consulta ni ofrece APIs de control, configuración o escritura. El listado se conserva en memoria durante cinco minutos para reducir inicios de sesión y llamadas al fabricante.

## Conexión SolisCloud de solo lectura

En Render agregue como variables secretas `SOLISCLOUD_KEY_ID` y `SOLISCLOUD_KEY_SECRET`. `SOLISCLOUD_BASE_URL` es opcional y por defecto usa `https://www.soliscloud.com:13333`. La aplicación firma las solicitudes con HMAC-SHA1 en el servidor y no envía ni registra las claves en el navegador. El panel de SolisCloud consulta únicamente las plantas (`/v1/api/userStationList`) y los inversores (`/v1/api/inverterList`) autorizados para la cuenta. No se habilitan comandos de control ni escritura.

Para conectar SOLARMAN Smart, agregue en Render las variables secretas `SOLARMAN_APP_ID`, `SOLARMAN_APP_SECRET`, `SOLARMAN_EMAIL` y `SOLARMAN_PASSWORD_SHA256`. Esta última debe ser la contraseña de SOLARMAN convertida a SHA-256 hexadecimal en minúsculas; no se almacena la contraseña original. `SOLARMAN_BASE_URL` es opcional y por defecto usa `https://globalapi.solarmanpv.com`. Si SOLARMAN confirma que la cuenta es Business, agregue también `SOLARMAN_ORG_ID` con el identificador de empresa. El panel consulta solo plantas y dispositivos autorizados mediante SOLARMAN OpenAPI; no ejecuta comandos de control.

## Cotizaciones MLY

El módulo **Cotizaciones** permite cargar el libro XLSX para importar clientes, productos y datos de la empresa. Cada propuesta guardada conserva los datos del cliente, el resumen técnico, las condiciones comerciales, todos los renglones y los totales. El historial permite volver a abrirla e imprimirla o guardarla como PDF.

En el uso local, la aplicación guarda en `data/cotizaciones.sqlite3`. En Render, las cotizaciones se guardan en tu Google Drive mediante un Apps Script asociado a la hoja; Render no usa su disco para ese historial. Abre el libro convertido, ve a **Extensiones → Apps Script**, pega el archivo `Cotizaciones.gs`, guarda y ejecuta una vez `initializeConnection`. Autoriza el acceso y copia el token del registro de ejecución. Despliega como aplicación web ejecutada por ti, con acceso **Cualquier persona**. En Render se configuran `APPS_SCRIPT_EXEC_URL` y `APPS_SCRIPT_TOKEN` como secretos. No envíes el token en el chat ni lo guardes en GitHub.

### Galería de proyectos

El inicio muestra las fotografías publicadas de proyectos MLY. El usuario administrador puede cargar hasta 10 fotos por operación, editarlas, reemplazarlas, ordenarlas, elegir la portada, ocultarlas o eliminarlas. Se aceptan JPEG, PNG y WebP de hasta 15 MB; el navegador las convierte a JPEG optimizado. El servidor valida el formato, el tamaño y las dimensiones antes de guardarlas. En Render, los originales quedan en una carpeta privada de Google Drive y los metadatos/miniaturas en la pestaña `Galeria_Proyectos`; no se utiliza el disco temporal de Render ni se requieren nuevas variables de entorno. El uso local usa `data/galeria.sqlite3`, que se crea automáticamente.

Para activar la persistencia de galería en Drive después de actualizar `Cotizaciones.gs`, ejecuta una sola vez `initializeGalleryStorage` desde el editor de Apps Script y autoriza el acceso adicional a Google Drive. Esto crea la carpeta privada y la pestaña de metadatos sin reiniciar el token ni la conexión actual. Luego actualiza la implementación existente con una nueva versión, conservando su URL y configuración. Render continuará usando los secretos existentes `APPS_SCRIPT_EXEC_URL` y `APPS_SCRIPT_TOKEN`.

Apps Script no requiere que la app use una cuenta de servicio de Google Cloud; las ejecuciones están sujetas a las cuotas de Apps Script de tu cuenta. Consulta [publicar un web app de Apps Script](https://developers.google.com/apps-script/guides/web) y [sus cuotas](https://developers.google.com/apps-script/guides/services/quotas).

### Portafolio público de servicios

La ruta pública `/proyectos` presenta proyectos y servicios; los servicios se administran con una sesión de usuario `admin`. El catálogo inicial de seis categorías se crea en `Portafolio_Servicios` al actualizar el Apps Script y consultar el portafolio. Las fotos de servicios se optimizan en el navegador y se conservan en la carpeta privada de Drive `MLY SolarOps - Portafolio de servicios`; sus metadatos y miniaturas permanecen en la hoja. No se usa almacenamiento temporal de Render ni precios fijos.

Para activar el portafolio en Render, actualiza `Cotizaciones.gs` en el proyecto Apps Script y vuelve a implementar una nueva versión conservando la URL existente, igual que en las actualizaciones anteriores. No cambies `APPS_SCRIPT_EXEC_URL` ni `APPS_SCRIPT_TOKEN`. La página pública muestra solo servicios publicados; la administración y las APIs de edición requieren rol `admin`.

Configura `PUBLIC_QUOTE_EMAIL` y `PUBLIC_QUOTE_WHATSAPP_PHONE` en Render para mostrar dos opciones de contacto en cada servicio. El correo debe ser una dirección válida y el teléfono debe incluir el código del país (solo se conservan sus dígitos, por ejemplo `573001234567`). Cada opción abre un mensaje de cotización con el nombre del servicio. La variable anterior `PUBLIC_QUOTE_CONTACT_URL` sigue siendo compatible con destinos `mailto:` y `https://wa.me/`. El número configurado será visible para cualquier visitante; usa una línea comercial cuando esté disponible. Entra a `/proyectos` con tu sesión de administrador para cargar una foto representativa para cada servicio; hasta entonces se muestra una ilustración corporativa de reemplazo.
