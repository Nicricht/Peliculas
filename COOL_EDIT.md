# AutoShort: edición musical local

## Estado y decisiones

El modo de exportación por lotes de AutoShort v20 sigue disponible. El nuevo
botón **Edición musical: Híbrido / Cool Edit / Conversacional** abre una ventana separada
que produce un edit por ejecución y un manifiesto JSON. No requiere Internet,
servicios de pago ni GPU. La pista musical se selecciona del disco; no se
incluyen canciones comerciales ni se descargan canciones.

El motor actual ya tenía FFmpeg, recorte vertical, silencio acústico, cambios de
tono, correcciones visuales, efectos periódicos, verificación y reanudación de
exportaciones. No tenía beat tracking ni transcripción/subtítulos. Este cambio
reutiliza el motor para conversación y añade una planificación musical
independiente, sin reemplazar el flujo por lotes.

## Investigación audiovisual

Los siguientes son patrones de edición y propuestas de dirección, no garantías
de viralidad ni reglas universales. Se revisaron ejemplos públicos de plantillas
verticales de beat sync/Phonk y documentación de curvas de velocidad. No se
copiaron plantillas, músicas, personajes ni clips externos.

| Tipo | Patrón visual | Adaptación al motor |
|---|---|---|
| Phonk | Percusión dominante, build-up, drop, cortes de impacto | Corte sobre golpes, acento drop y rampas |
| Anime | Gestos, pose, impacto y movimiento de cámara | Priorizar cambio/movimiento; zoom/glitch puntuales |
| Character | Presentación, detalle, clímax del personaje | Plano inicial limpio y título opcional en el drop |
| Football | Preparación, acción, celebración | Movimiento; desaceleración y montaje de golpes |
| Gaming | Acción, reacción, highlight | Cortes más densos, acentos sin cubrir centro |
| Movie | Contraste entre planos, atmósfera, revelación | Corrección contenida, cortes duros y velo breve |
| Sigma | Actitud, contraste, golpe y pausa | Build-up visual sobrio, drop y pocos efectos |
| Velocity | Alternancia suave de velocidad | Mapeo temporal continuo, sin modificar música |
| Cinematic | Contraste de ritmo, encuadre y espacio negativo | Perfil visual existente y acentos moderados |
| Transition | Cambios de plano con continuidad visual/impactos | Corte musical, máscara deslizante y glitch |

Ejemplos y fuentes: [Beat Sync Slow](https://www.capcut.com/template-detail/beat-sync-slow/7347114443706240258),
[Beatsync Phonk](https://www.capcut.com/template-detail/Beatsync-phonk/7337707087679474951),
[Phonk Football Edit](https://www.capcut.com/template-detail/Phonk-football-edit/7555501940075941173),
[Speed Curves](https://www.capcut.com/tools/speed-ramp).
Son referencias de patrones, no material que se descarga ni reutiliza.

## Herramientas examinadas y decisión

Estimaciones relativas para esta arquitectura, no benchmarks comparables ni
mediciones universales. El coste de CPU y memoria depende de resolución,
duración, filtros y hardware.

| Herramienta/repositorio | Costo/licencia | RAM/CPU relativas | GPU obligatoria | Calidad/uso y decisión |
|---|---|---|---|---|
| [FFmpeg](https://ffmpeg.org/ffmpeg-filters.html) | Libre LGPL/GPL según compilación | Media en render, baja en análisis | No | Filtros, H.264, FPS, mezcla; núcleo elegido |
| [NumPy FFT](https://numpy.org/doc/stable/reference/routines.fft.html) | Libre, BSD | Baja con proxies y lotes | No | Cálculo espectral; elegido como única dependencia nueva |
| [librosa](https://librosa.org/doc/main/api/generated/librosa.beat.beat_track.html) | Libre, ISC | Baja-media; más dependencias y arranque | No | Beat tracking más sofisticado; referencia, no obligatorio |
| [PySceneDetect](https://www.scenedetect.com/download/) | Libre, BSD-3 | Baja-media según vídeo | No | Detección de escenas; opcional existente, no nueva dependencia |
| [OpenCV](https://docs.opencv.org/4.5.2/d2/d84/group__optflow.html) | Libre, Apache 2 en versiones actuales | Media-alta para flujo denso | No | Tracking/flujo óptico; evitar por ahora |
| [MoviePy](https://github.com/Zulko/moviepy) | Libre, MIT | Media-alta al manipular matrices de frames | No | API amigable; innecesaria sobre FFmpeg existente |
| [Auto-Editor](https://github.com/WyattBlue/auto-editor) | Código abierto | Variable; CPU | No | Cortes por audio/movimiento; ya tenemos silencios |
| [DaVinci Resolve](https://www.blackmagicdesign.com/products/davinciresolve) | Free y Studio propietario | Alta en edición compleja | Depende del sistema; muy orientado a GPU | Gran editor manual, no base de automatización ligera |
| [Resolve Studio y APIs](https://www.blackmagicdesign.com/products/davinciresolve/studio) | Studio comercial, scripting remoto/automatización | Alta | Depende | No exigir licencia ni integrar en esta fase |

Librosa describe beat tracking como un proceso de medir onsets, estimar tempo
y escoger picos compatibles. Implementamos una aproximación original ligera
con FFT, sin copiar su implementación. FFmpeg realiza los filtros directamente
en código nativo. Se usan algoritmos clásicos, no IA.

## Arquitectura

1. FFprobe comprueba duración, pistas y formato. Inicio del vídeo y música
   configurables en segundos.
2. FFmpeg obtiene un máximo de 60 s de PCM mono a 22050 Hz. FFT por lotes de
   256 ventanas; novedad espectral en tres bandas y umbrales locales. Kick,
   snare, drop y cambios sostenidos de energía son inferencias acústicas.
3. Autocorrelación estima BPM; ventanas de cuatro segundos comprueban cambios
   sostenidos de tempo. No se inventan beats si no hay señal.
4. Un proxy de vídeo 96×54 y 4 FPS (hasta 180 s) mide diferencias de imagen,
   posibles cambios de escena y movimiento. El plan conserva el orden temporal,
   elige dentro de zonas proporcionales y prioriza mayor cambio visual.
5. Cada corte corresponde a un onset real del analizador, redondeado al frame
   de salida. Los drops tienen prioridad frente a un corte ordinario próximo.
   Los perfiles Suave, Equilibrada e Intensa controlan separación mínima,
   zoom y rampa. Intensa puede repetir brevemente un plano sobre un golpe.
6. Se renderiza un plano a la vez: mapeo de PTS continuo (derivada positiva),
   slow/fast, zoom con retorno, shake moderado, flash breve en drops y limitado
   en frecuencia, mezcla temporal de tres frames, aberración cromática, máscara
   negra deslizante, título opcional y perfil visual existente. No se aplica
   una colección de efectos a todos los frames.
7. Se comprueba el número exacto de frames de cada plano, se concatenan sin
   recodificar los planos, se normaliza y añade AAC de la pista musical local.
   Cool Edit silencia el sonido original por diseño; conversación lo conserva.
8. FFprobe comprueba vídeo H.264, AAC, FPS, dimensiones, duración y diferencia
   entre pistas. El MP4 y el registro .edit.json se publican al finalizar.
   Los temporales se eliminan al terminar o cancelar.

## Uso

Requisitos existentes de AutoShort: Python 3.10+, Tkinter, ffmpeg y ffprobe
en PATH. Cool Edit e Híbrido necesitan NumPy:

    py -m pip install -r requirements-cool.txt

    py main.py

Pulsa **Edición musical: Híbrido / Cool Edit / Conversacional**. Híbrido es la selección inicial de la ventana. Selecciona vídeo local,
pista musical, archivo MP4 nuevo, nota de licencia, duración 5–60 s, intensidad,
30 o 60 FPS y resolución. Los valores predeterminados son 1080×1920, 30 FPS,
15 s y Equilibrada. En Cool Edit puedes ingresar un título breve. Genera y
abre el resultado. No se sobrescriben exportaciones anteriores.

Conversacional usa el mismo núcleo de silencios y render que el programa
original, con efectos decorativos desactivados. Conserva la voz y añade música
al volumen indicado. Si existe un SRT externo o un subtítulo de texto incrustado,
lo remapea a los intervalos conservados y a la velocidad 1,20× y lo quema en
el vídeo. No transcribe automáticamente audio; sin subtítulos de entrada no los
inventa. FFmpeg necesita el filtro subtitles/libass para quemar texto.

El archivo .edit.json incluye licencia declarada, BPM estimados, eventos,
cambios de tempo y energía, planos, FPS y formato verificado. La licencia es
un registro aportado por el usuario, no una comprobación legal ni garantía de
autorización de publicación. También se requieren derechos sobre el vídeo.

## Pruebas y límites

Ejecutar:

    py -m unittest -v test_autoshort test_cool_edit

Las pruebas nuevas comprueban pulsos de 120 BPM, cambio 120→150 BPM, kick y
snare heurísticos, drop, ausencia de beats en silencio, intensidad, prioridad
de drop, cortes y límites de frames, cancelación, licencia requerida, SRT
remapeado, render de filtros, exportaciones reales 720p30 y 1080p60 y modo
conversacional. La suite histórica comprueba el motor por lotes.

No se reconoce identidad, emociones, goles o argumentos de películas: el
movimiento y los cambios de escena son aproximaciones. Tempo/octava, kick,
snare y drops pueden confundirse en música compleja. El error de cuantización
mide la diferencia entre onset detectado y frame, no la exactitud perceptual
respecto a una pista desconocida. El motion blur es temporal (no flujo óptico)
y 60 FPS no crea detalle nuevo de un original de 24/30 FPS. La máscara es
geométrica, no segmentación de personas. No se aplica conversión HDR a SDR
especializada. No hay prueba en Windows físico; los resultados son del
entorno Linux de pruebas. La aplicación no necesita el generador de sonido
empleado solamente para crear una pista original de demostración.

### Medición real de la muestra

Se exportó una muestra de 15 s con vídeo proporcionado y pista instrumental
Phonk original de 16 s. Resultado: 1080×1920, 30 FPS, H.264/AAC, 13 planos,
BPM estimado 139,9, error máximo de ajuste al frame 16,14 ms y diferencia
de duración audio-vídeo 0,000 s. Tiempo de ejecución medido: 22,95 s.
Pico RSS medido en Linux: Python 37.580 KiB y mayor subproceso 411.360 KiB.
No son mediciones del portátil del usuario ni de consumo total de todos los
procesos concurrentes. Los 19 onsets fuertes de la pista se mantuvieron en
los mismos frames de análisis en la mediana y percentil 90 (resolución 9,98 ms).

Se eligió música original solo para demostrar el flujo; el software no genera
ni busca pistas por Internet. El usuario elige su propio archivo autorizado.

## Modo Híbrido: diálogo y Cool Edit en el mismo MP4

El flujo mantiene los planos y la voz en orden, elimina partes de pausas largas
y conserva hasta 1,2 s de la pausa original (más márgenes) para dar espacio a
acentos musicales. La pista local se normaliza y mezcla desde el inicio musical
elegido. El volumen es bajo durante el audio original y sube suavemente dentro
de pausas acústicas verificadas. No se corta una conversación para alinearla a un
beat. Si la música termina antes del diálogo, el diálogo continúa.

Se analizan beats y drops sobre el tiempo final. Se aplican zooms sincronizados
también durante el diálogo, con intensidad moderada, y se reservan los impactos,
shake, glitch, destellos y variaciones locales de velocidad para pausas
identificadas. La rampa de vídeo se ancla en el inicio y fin de cada pausa, de
modo que no desplaza las intervenciones siguientes. El SRT, cuando existe, se
retima y sus intervalos se protegen además contra los efectos fuertes.

En el modo Híbrido, además, el audio original de los personajes recibe
acentos breves de tono: tres eventos cada diez segundos, separados por unos
3,33 s, alternando grave y agudo (±3 semitonos). Se procesan fragmentos de
0,82 s con FFmpeg y se recompone la pista para conservar la duración y la
sincronización; la música y los efectos sonoros no reciben estos cambios.
Los tiempos y direcciones quedan registrados en `.edit.json`.

El filtro de pausas es acústico, no un detector de voz semántico: música o ruido
en la pista original pueden impedir detectar pausas. En audio continuo se
mantienen los zooms y la música de fondo, sin saltos ni rampas agresivas que
puedan desincronizar la voz. El programa no genera transcripciones.

El manifiesto `.edit.json` incluye acentos en fotogramas, zonas de baja energía,
rampas locales y confirmación de que el flujo conserva el audio original. Las
pruebas del modo híbrido comprueban protección de SRT, prioridad de drops,
sincronización, preservación del audio y música simultáneos, y continuación
del diálogo cuando la pista musical es más corta.


## Perfil visual y sonoro exagerado

El editor musical abre ahora con intensidad **Intensa**. Se reforzaron los zooms,
el shake, los flashes, el glitch, el motion blending y las rampas de velocidad.
En el modo Híbrido, los cambios de tono del diálogo original son más notorios:
tres acentos cada diez segundos, alternando grave/agudo, de 1 segundo y ±5,5
semitonos. La música sube más durante las pausas.

**Se conserva sin cambios el efecto sonoro de un segundo en bucle** del editor
por lotes: no se modificó su archivo de audio, frecuencia ni mezcla.
