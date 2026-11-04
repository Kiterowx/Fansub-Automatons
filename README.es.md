# Fansub Automatons

[English](README.md) | Español

Fansub Automatons es el backend de [Hephaestus Fansubber](https://github.com/Kiterowx/Kite-Aegisub-Scripts) para procesar imágenes, vídeo y audio desde Aegisub. Sus herramientas comparten un paquete Python y un entorno de ejecución.

## Herramientas

| Herramienta | Funciones del backend |
| --- | --- |
| Auto Drawing | Conversión de imágenes, SVG y secuencias a dibujos ASS. |
| Auto Mask | Detección de superficies, máscaras y reconstrucción de fondos. |
| Auto Motion | Seguimiento de movimiento y generación de datos para los carteles. |
| Auto Timing | Separación de voces, señales de audio, formas de onda y extracción de fotogramas clave. |

Hephaestus también incluye Auto Blur, cuyo análisis se ejecuta dentro de Aegisub.

## Requisitos

- Windows x64 y Aegisub de 64 bits con LuaJIT y compatibilidad con Lua 5.2.
- Conexión a Internet para obtener herramientas, bibliotecas y modelos.
- El instalador exige **6 GiB libres con CPU** o **14 GiB con CUDA** para crear un entorno nuevo. Estas cifras incluyen una reserva de 2 GiB; los modelos y los archivos de trabajo requieren espacio adicional.

El instalador prepara Python 3.13.7, las bibliotecas Python, FFmpeg, FFprobe, SCXvid y las dependencias Lua. Comprueba los archivos mediante SHA-256 y verifica las firmas de Python Software Foundation antes de utilizar el intérprete.

## Instalación

### Desde Aegisub

Con Hephaestus Fansubber instalado, abre **Hephaestus Fansubber → Install → All automatons**. El instalador descarga la última release estable de este repositorio, verifica su SHA-256 y prepara el entorno compartido. Al terminar, selecciona **Automation → Rescan Autoload Dir**.

El menú Install también consulta las nuevas releases cuando el backend ya está instalado. Las descargas verificadas se reutilizan. Si una descarga falla, el entorno instalado sigue disponible.

### Instalación manual

1. Descarga y extrae el paquete de Fansub Automatons, o clona su repositorio. Cierra Aegisub antes de instalar.
2. Abre PowerShell en esa carpeta y ejecuta:

   ```powershell
   .\Install.cmd
   ```

3. Al terminar, abre Aegisub y selecciona **Automation → Rescan Autoload Dir**. Las herramientas aparecen en **Hephaestus Fansubber → Automatons**.

La instalación es por usuario y usa estas ubicaciones predeterminadas:

| Contenido | Carpeta |
| --- | --- |
| Entorno Python, herramientas y modelos | `%LOCALAPPDATA%\Kiterow\Fansub Automatons` |
| Scripts y módulos de Aegisub | `%APPDATA%\Aegisub\automation` |

Todos los proyectos de subtítulos del usuario comparten este entorno. Por defecto, los modelos de Auto Mask se guardan en `models` y los de separación de voces en `models\audio`, dentro de la carpeta del entorno.

Para un perfil portátil, indica la carpeta que contiene `automation`:

```powershell
.\Install.cmd --aegisub "D:\Aegisub"
```

El modo `auto` elige CPU o CUDA según el controlador de NVIDIA. Puedes fijar CPU al instalar:

```powershell
.\Install.cmd --compute cpu
```

Usa `--home` para elegir otra ubicación del entorno. Mantén la misma ruta en las instalaciones posteriores para reutilizarlo; una ruta distinta crea una instalación separada:

```powershell
.\Install.cmd --home "D:\Fansub Automatons"
```

## Uso desde Aegisub

El menú **Hephaestus Fansubber** reúne las herramientas y su configuración:

| Menú | Uso |
| --- | --- |
| Automatons | Abrir Auto Drawing, Auto Mask, Auto Motion, Auto Timing o Auto Blur. |
| Install | Instalar o reparar el backend, las herramientas multimedia y los modelos de Auto Mask. |
| Check | Consultar el estado de los componentes. **Details** muestra el diagnóstico. |
| Configure | Elegir la carpeta de instalación y el uso de CPU o CUDA. |

Auto Mask obtiene sus modelos durante la instalación. Los modelos de separación de voces se descargan al utilizar cada perfil por primera vez.

El menú Install conserva los paquetes descargados en la carpeta de instalación del usuario. Los paquetes extraídos manualmente se pueden retirar después de instalar. Las herramientas se ejecutan desde el entorno instalado.

## Actualización y recuperación

Para actualizar, abre **Hephaestus Fansubber → Install → All automatons**, o ejecuta `Install.cmd` desde la carpeta de la nueva versión. El instalador reutiliza los componentes compatibles, comprueba el entorno y activa los cambios cuando termina la verificación.

Las macros anteriores de los Autos se sustituyen por Hephaestus. Los atajos reconocidos se migran y los archivos reemplazados se respaldan en `Aegisub Maintenance\Fansub Automatons`, dentro de la carpeta Documentos. Los entornos Python anteriores se conservan.

Si la instalación se interrumpe, vuelve a ejecutar `Install.cmd`. Antes de continuar, el instalador recupera las activaciones pendientes. Para revisar una instalación existente, abre **Hephaestus Fansubber → Check → All automatons**.

## Licencia

El backend se distribuye bajo la [licencia MIT](LICENSE). Las dependencias Lua conservan sus [licencias originales](LICENSES/); la licencia de FFmpeg se instala junto a sus ejecutables.
