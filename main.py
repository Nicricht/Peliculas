import os
import math
import re
import shutil
import subprocess
import threading
import queue
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}


def find_executable(name):
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        Path(r"C:\ffmpeg\bin") / f"{name}.exe",
        Path(r"C:\Program Files\FFmpeg\bin") / f"{name}.exe",
        Path.home() / "ffmpeg" / "bin" / f"{name}.exe",
    ):
        if candidate.exists():
            return str(candidate)
    return None


def run_capture(command):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=flags)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "Error desconocido")[-3000:])
    return result.stdout.strip()


def probe_duration(ffprobe, video):
    value = run_capture([
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video)
    ])
    duration = float(value)
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("La duración del vídeo no es válida.")
    return duration


def detect_scene_changes(ffmpeg, video, threshold=0.30):
    """Obtiene marcas de cambio visual usando el detector scene de FFmpeg."""
    command = [
        ffmpeg, "-hide_banner", "-i", str(video),
        "-vf", f"select='gt(scene,{threshold})',showinfo",
        "-an", "-f", "null", "-"
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=flags)
    log = result.stderr or ""
    times = []
    for match in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", log):
        value = float(match.group(1))
        if value > 0:
            times.append(value)
    return sorted(set(times))


def build_cut_plan(duration, target_seconds, mode="fixed", scene_times=None, tolerance=8):
    """Crea intervalos consecutivos. En modo escena, acerca los límites a cortes visuales."""
    boundaries = [0.0]
    cursor = 0.0
    scene_times = scene_times or []
    while cursor + target_seconds < duration:
        target = cursor + target_seconds
        chosen = target
        if mode == "scene":
            candidates = [t for t in scene_times
                          if cursor + max(5, target_seconds * 0.65) <= t <=
                          min(duration - 1, target + tolerance)]
            if candidates:
                chosen = min(candidates, key=lambda t: abs(t - target))
        if chosen <= cursor:
            chosen = target
        boundaries.append(chosen)
        cursor = chosen
    boundaries.append(duration)
    return [(boundaries[i], boundaries[i + 1]) for i in range(len(boundaries) - 1)
            if boundaries[i + 1] - boundaries[i] > 0.25]


def safe_stem(path):
    name = Path(path).stem
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:80] or "video"


def make_video_filter(output_format, resolution, mirror, zoom, glitch, interval, fill_mode):
    filters = []
    if output_format == "vertical":
        height = int(resolution)
        width = round(height * 9 / 16)
        if fill_mode == "blur":
            # Fondo ampliado y desenfocado, con el vídeo completo encima.
            filters.append(
                f"split=2[bg][fg];"
                f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},boxblur=20:2[blur];"
                f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[front];"
                f"[blur][front]overlay=(W-w)/2:(H-h)/2,setsar=1"
            )
        elif fill_mode == "fit":
            filters.append(
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
            )
        else:
            filters.append(
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1"
            )
    if mirror:
        filters.append("hflip")
    if zoom:
        # Zoom suave y periódico usando expresiones de tiempo, sin listas gigantes.
        if output_format == "vertical":
            w, h = round(int(resolution) * 9 / 16), int(resolution)
        else:
            w, h = 1280, 720
        filters.append(
            f"scale=iw*1.08:ih*1.08,"
            f"crop=iw/1.08:ih/1.08,"
            f"scale={w}:{h}"
        )
    if glitch:
        # Destello RGB corto y periódico, sin generar listas de intervalos.
        enable = f"gte(t,5)*lt(mod(t-5,{interval}),0.10)"
        filters.append(f"rgbashift=rh=3:rv=0:bh=-3:bv=0:enable='{enable}'")
    # Acabado moderado: contraste, saturación y nitidez sin filtros pesados.
    filters.append("eq=contrast=1.04:saturation=1.06:brightness=0.005")
    filters.append("unsharp=5:5:0.35:3:3:0.0")
    return ",".join(filters) if filters else None


class AutoShortApp:
    def __init__(self, root):
        self.root = root
        root.title("AutoShort")
        root.geometry("820x850")
        root.minsize(720, 720)
        root.configure(bg="#f4f6f8")

        self.video = tk.StringVar()
        self.output = tk.StringVar()
        self.duration = tk.StringVar(value="60")
        self.resolution = tk.StringVar(value="1080")
        self.output_format = tk.StringVar(value="vertical")
        self.cut_mode = tk.StringVar(value="scene")
        self.scene_tolerance = tk.StringVar(value="8")
        self.fill_mode = tk.StringVar(value="crop")
        self.mirror = tk.BooleanVar(value=False)
        self.zoom = tk.BooleanVar(value=True)
        self.glitch = tk.BooleanVar(value=True)
        self.effect_interval = tk.StringVar(value="15")
        self.status = tk.StringVar(value="Selecciona un vídeo para comenzar.")
        self.detail = tk.StringVar(value="Listo")
        self.progress_value = tk.DoubleVar(value=0)
        self.videos_total = tk.StringVar(value="Vídeos por crear: --")
        self.videos_created = tk.StringVar(value="Vídeos creados: 0")
        self.progress_text = tk.StringVar(value="Esperando análisis")

        self.events = queue.Queue()
        self.worker = None
        self.cancel_requested = False
        self.current_process = None
        self.ffmpeg = find_executable("ffmpeg")
        self.ffprobe = find_executable("ffprobe")
        self.cut_plan = []
        self.plan_video = None
        self.build_ui()
        self.check_tools()
        root.after(150, self.poll_events)

    def build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#f4f6f8")
        style.configure("Card.TFrame", background="white")
        style.configure("TLabel", background="#f4f6f8", foreground="#1f2937",
                        font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 23, "bold"), foreground="#172033")
        style.configure("CardTitle.TLabel", background="white", font=("Segoe UI", 11, "bold"))
        style.configure("TButton", font=("Segoe UI", 10), padding=(10, 7))
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 9))

        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="AutoShort", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Cortes inteligentes con revisión antes de exportar",
                  foreground="#64748b").pack(anchor="w", pady=(0, 12))

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 9))
        ttk.Label(card, text="1. Vídeo de entrada", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 7))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.video).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Seleccionar vídeo", command=self.choose_video).pack(side="left", padx=(7, 0))

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 9))
        ttk.Label(card, text="2. Cortes y formato", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 7))
        grid = ttk.Frame(card, style="Card.TFrame")
        grid.pack(fill="x")
        ttk.Label(grid, text="Duración objetivo", background="white").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.duration, state="readonly",
                     values=("15", "30", "60", "90"), width=9).grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="segundos", background="white", foreground="#64748b").grid(row=0, column=2, padx=7)
        ttk.Label(grid, text="Modo de corte", background="white").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.cut_mode, state="readonly",
                     values=("fixed", "scene"), width=9).grid(row=1, column=1, sticky="w")
        ttk.Label(grid, text="Fijo o ajustar a cambios de escena", background="white",
                  foreground="#64748b").grid(row=1, column=2, padx=7)
        ttk.Label(grid, text="Formato", background="white").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.output_format, state="readonly",
                     values=("vertical", "original"), width=9).grid(row=2, column=1, sticky="w")
        ttk.Label(grid, text="Resolución", background="white").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.resolution, state="readonly",
                     values=("720", "1080"), width=9).grid(row=3, column=1, sticky="w")
        ttk.Label(grid, text="Relleno vertical", background="white").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.fill_mode, state="readonly",
                     values=("blur", "crop", "fit"), width=9).grid(row=4, column=1, sticky="w")
        ttk.Label(grid, text="Fondo desenfocado / recorte / barras", background="white",
                  foreground="#64748b").grid(row=4, column=2, padx=7)
        ttk.Label(grid, text="Tolerancia de escena (segundos)", background="white").grid(row=5, column=0, sticky="w", pady=4)
        ttk.Combobox(grid, textvariable=self.scene_tolerance, state="readonly",
                     values=("3", "5", "8", "12"), width=9).grid(row=5, column=1, sticky="w")

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 9))
        ttk.Label(card, text="3. Efectos visuales", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Checkbutton(card, text="Espejo horizontal", variable=self.mirror).pack(anchor="w", pady=1)
        ttk.Checkbutton(card, text="Zoom", variable=self.zoom).pack(anchor="w", pady=1)
        ttk.Checkbutton(card, text="Glitch periódico", variable=self.glitch).pack(anchor="w", pady=1)
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(5, 0))
        ttk.Label(row, text="Frecuencia:", background="white").pack(side="left")
        ttk.Combobox(row, textvariable=self.effect_interval, state="readonly",
                     values=("10", "15", "20", "30"), width=7).pack(side="left", padx=7)
        ttk.Label(row, text="segundos", background="white", foreground="#64748b").pack(side="left")

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x", pady=(0, 9))
        ttk.Label(card, text="4. Carpeta de destino", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 7))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.output).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Elegir carpeta", command=self.choose_output).pack(side="left", padx=(7, 0))

        row = ttk.Frame(outer)
        row.pack(fill="x", pady=5)
        self.plan_button = ttk.Button(row, text="Analizar y revisar cortes", command=self.create_plan)
        self.plan_button.pack(side="left")
        self.start_button = ttk.Button(row, text="Exportar Shorts", style="Accent.TButton",
                                       command=self.export_plan, state="disabled")
        self.start_button.pack(side="left", padx=7)
        self.cancel_button = ttk.Button(row, text="Cancelar", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="left")
        ttk.Button(row, text="Abrir salida", command=self.open_output).pack(side="right")

        # Panel de progreso integrado en la ventana principal: no abre pestañas ni ventanas adicionales.
        progress_card = ttk.Frame(outer, style="Card.TFrame", padding=12)
        progress_card.pack(fill="x", pady=(9, 0))
        stats = ttk.Frame(progress_card, style="Card.TFrame")
        stats.pack(fill="x")
        ttk.Label(stats, text="Progreso de generación", style="CardTitle.TLabel").pack(side="left")
        ttk.Label(stats, textvariable=self.videos_total,
                  background="white", font=("Segoe UI", 10, "bold")).pack(side="right", padx=(8, 0))
        ttk.Label(progress_card, textvariable=self.videos_created,
                  background="white", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(7, 0))
        ttk.Progressbar(progress_card, variable=self.progress_value, maximum=100).pack(fill="x", pady=7)
        ttk.Label(progress_card, textvariable=self.progress_text,
                  background="white", foreground="#475569").pack(anchor="w")
        ttk.Label(outer, textvariable=self.status, wraplength=760).pack(anchor="w", pady=(7, 0))
        ttk.Label(outer, textvariable=self.detail, foreground="#64748b").pack(anchor="w", pady=(3, 0))
        ttk.Label(outer, text="Todo el procesamiento es local. El audio original se conserva.",
                  foreground="#64748b").pack(anchor="w", side="bottom", pady=(10, 0))

    def check_tools(self):
        if not self.ffmpeg or not self.ffprobe:
            self.status.set("No se encontró FFmpeg y/o FFprobe. Revisa LEEME.txt.")
        else:
            self.status.set("FFmpeg y FFprobe detectados. Selecciona un vídeo.")

    def choose_video(self):
        paths = filedialog.askopenfilenames(
            title="Seleccionar uno o varios vídeos",
            filetypes=[("Vídeos", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"), ("Todos", "*.*")]
        )
        if paths:
            # Esta primera interfaz procesa un vídeo por plan; permite seleccionar varios
            # en la siguiente iteración. Evitamos aparentar un lote no implementado.
            self.video.set(paths[0])
            if not self.output.get():
                self.output.set(str(Path(paths[0]).parent / "AutoShort_Output"))
            if len(paths) > 1:
                messagebox.showinfo("Selección", "Por ahora se utilizará el primer vídeo seleccionado.")

    def choose_output(self):
        path = filedialog.askdirectory()
        if path:
            self.output.set(path)

    def current_video(self):
        path = Path(self.video.get().strip().strip('"'))
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("Selecciona un archivo de vídeo compatible.")
        if not self.ffmpeg or not self.ffprobe:
            raise ValueError("No se encontró FFmpeg y/o FFprobe.")
        return path

    def create_plan(self):
        try:
            video = self.current_video()
            seconds = int(self.duration.get())
            tolerance = int(self.scene_tolerance.get())
        except Exception as exc:
            messagebox.showerror("No se puede analizar", str(exc))
            return
        self.plan_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.status.set("Analizando duración y cambios de escena...")
        self.worker = threading.Thread(target=self.plan_worker,
                                       args=(video, seconds, self.cut_mode.get(), tolerance),
                                       daemon=True)
        self.worker.start()

    def plan_worker(self, video, seconds, mode, tolerance):
        try:
            duration = probe_duration(self.ffprobe, video)
            scenes = detect_scene_changes(self.ffmpeg, video) if mode == "scene" else []
            plan = build_cut_plan(duration, seconds, mode, scenes, tolerance)
            self.events.put(("plan", str(video), plan, len(scenes)))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def show_plan(self, video, plan, scene_count):
        self.cut_plan = plan
        self.plan_video = video
        self.videos_total.set(f"Vídeos por crear: {len(plan)}")
        self.videos_created.set("Vídeos creados: 0")
        self.progress_text.set(f"0 de {len(plan)} vídeos creados")
        self.progress_value.set(0)
        window = tk.Toplevel(self.root)
        window.title("Revisar cortes de AutoShort")
        window.geometry("570x430")
        window.transient(self.root)
        ttk.Label(window, text=f"Se encontraron {len(plan)} Shorts. Cambia un límite si lo necesitas.",
                  wraplength=530).pack(anchor="w", padx=14, pady=12)
        tree = ttk.Treeview(window, columns=("start", "end", "duration"), show="headings", height=12)
        for col, title, width in (("start", "Inicio", 140), ("end", "Fin", 140), ("duration", "Duración", 140)):
            tree.heading(col, text=title)
            tree.column(col, width=width, anchor="center")
        tree.pack(fill="both", expand=True, padx=14)
        def fmt(v):
            m, s = divmod(int(v), 60)
            h, m = divmod(m, 60)
            return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
        def refresh():
            tree.delete(*tree.get_children())
            for i, (a, b) in enumerate(self.cut_plan):
                tree.insert("", "end", iid=str(i), values=(fmt(a), fmt(b), f"{b-a:.1f} s"))
        def adjust(delta):
            selected = tree.selection()
            if not selected:
                messagebox.showinfo("Revisar", "Selecciona un Short para ajustar su final.", parent=window)
                return
            idx = int(selected[0])
            if idx >= len(self.cut_plan) - 1:
                messagebox.showinfo("Revisar", "El último límite corresponde al final del vídeo.", parent=window)
                return
            start, end = self.cut_plan[idx]
            next_start, next_end = self.cut_plan[idx + 1]
            new_boundary = end + delta
            if new_boundary <= start + 2 or new_boundary >= next_end - 2:
                messagebox.showwarning("Límite", "El ajuste dejaría un fragmento demasiado corto.", parent=window)
                return
            self.cut_plan[idx] = (start, new_boundary)
            self.cut_plan[idx + 1] = (new_boundary, next_end)
            refresh()
            tree.selection_set(str(idx))
        buttons = ttk.Frame(window)
        buttons.pack(fill="x", padx=14, pady=10)
        ttk.Button(buttons, text="Vista previa", command=lambda: self.preview_selected(tree)).pack(side="left")
        ttk.Button(buttons, text="Acortar 1 s", command=lambda: adjust(-1)).pack(side="left", padx=6)
        ttk.Button(buttons, text="Alargar 1 s", command=lambda: adjust(1)).pack(side="left")
        ttk.Button(buttons, text="Aceptar plan", command=window.destroy).pack(side="right")
        refresh()
        self.start_button.configure(state="normal")
        self.status.set(f"Plan listo: {len(plan)} Shorts; {scene_count} cambios de escena detectados.")
        self.detail.set("Revisa los límites antes de exportar.")

    def preview_selected(self, tree):
        selected = tree.selection()
        if not selected:
            messagebox.showinfo("Vista previa", "Selecciona primero un Short de la lista.")
            return
        index = int(selected[0])
        start, end = self.cut_plan[index]
        preview_dir = Path(os.getenv("TEMP", str(Path.home()))) / "AutoShort_Previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        preview_file = preview_dir / f"preview_short_{index + 1:03d}.mp4"
        self.status.set(f"Preparando vista previa del Short {index + 1}...")
        self.plan_button.configure(state="disabled")

        def worker():
            try:
                duration = min(8.0, end - start)
                command = [
                    self.ffmpeg, "-hide_banner", "-y", "-ss", f"{start:.3f}",
                    "-i", str(self.plan_video), "-t", f"{duration:.3f}",
                    "-map", "0:v:0", "-map", "0:a:0?", "-vf",
                    "scale=480:-2:force_original_aspect_ratio=decrease",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                    str(preview_file)
                ]
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                result = subprocess.run(command, capture_output=True, text=True,
                                        encoding="utf-8", errors="replace",
                                        creationflags=flags)
                if result.returncode:
                    raise RuntimeError((result.stderr or "No se pudo crear la vista previa.")[-2000:])
                self.events.put(("preview_ready", str(preview_file), index + 1))
            except Exception as exc:
                self.events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def export_plan(self):
        if not self.cut_plan or not self.plan_video:
            messagebox.showinfo("AutoShort", "Primero analiza y revisa los cortes.")
            return
        output = Path(self.output.get().strip()) if self.output.get().strip() else self.plan_video.parent / "AutoShort_Output"
        output.mkdir(parents=True, exist_ok=True)
        settings = (self.output_format.get(), self.resolution.get(), self.mirror.get(),
                    self.zoom.get(), self.glitch.get(), int(self.effect_interval.get()), self.fill_mode.get())
        self.start_button.configure(state="disabled")
        self.plan_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress_value.set(0)
        self.videos_total.set(f"Vídeos por crear: {len(self.cut_plan)}")
        self.videos_created.set("Vídeos creados: 0")
        self.progress_text.set(f"0 de {len(self.cut_plan)} vídeos creados")
        self.cancel_requested = False
        self.worker = threading.Thread(target=self.export_worker,
                                       args=(self.plan_video, output, list(self.cut_plan), settings),
                                       daemon=True)
        self.worker.start()

    def export_worker(self, video, output, plan, settings):
        try:
            output_format, resolution, mirror, zoom, glitch, interval, fill_mode = settings
            stem = safe_stem(video)
            for index, (start, end) in enumerate(plan):
                if self.cancel_requested:
                    self.events.put(("cancelled",))
                    return
                destination = output / f"{stem}_short_{index + 1:03d}.mp4"
                command = [self.ffmpeg, "-hide_banner", "-y", "-ss", f"{start:.3f}",
                           "-i", str(video), "-t", f"{end-start:.3f}",
                           "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
                vf = make_video_filter(output_format, resolution, mirror, zoom, glitch, interval, fill_mode)
                if vf:
                    command += ["-vf", vf]
                command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                            "-movflags", "+faststart", str(destination)]
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                           text=True, encoding="utf-8", errors="replace",
                                           creationflags=flags)
                self.current_process = process
                _, stderr = process.communicate()
                self.current_process = None
                if self.cancel_requested:
                    destination.unlink(missing_ok=True)
                    self.events.put(("cancelled",))
                    return
                if process.returncode:
                    destination.unlink(missing_ok=True)
                    raise RuntimeError((stderr or "FFmpeg no pudo procesar el vídeo.")[-3000:])
                self.events.put(("progress", (index + 1) / len(plan) * 100,
                                 index + 1, len(plan), destination.name))
            self.events.put(("done", str(output), len(plan)))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def cancel(self):
        self.cancel_requested = True
        if self.current_process and self.current_process.poll() is None:
            self.current_process.terminate()
        self.status.set("Cancelando...")

    def poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "plan":
                    self.plan_button.configure(state="normal")
                    _, video, plan, scene_count = event
                    self.show_plan(video, plan, scene_count)
                elif event[0] == "preview_ready":
                    _, preview_path, number = event
                    self.plan_button.configure(state="normal")
                    self.status.set(f"Vista previa del Short {number} lista.")
                    os.startfile(preview_path)
                elif event[0] == "progress":
                    _, percent, current, total, filename = event
                    self.progress_value.set(percent)
                    self.status.set(f"Exportando Short {current} de {total}")
                    self.videos_created.set(f"Vídeos creados: {current}")
                    self.progress_text.set(f"{current} de {total} vídeos creados")
                    self.detail.set(filename)
                elif event[0] == "done":
                    _, folder, total = event
                    self.progress_value.set(100)
                    self.videos_created.set(f"Vídeos creados: {total}")
                    self.progress_text.set(f"{total} de {total} vídeos creados · 100 %")
                    self.status.set(f"Completado: {total} Shorts generados.")
                    self.detail.set(folder)
                    self.finish()
                    messagebox.showinfo("AutoShort", f"Se generaron {total} Shorts en:\n{folder}")
                elif event[0] == "cancelled":
                    self.progress_text.set(f"Proceso detenido · {self.videos_created.get()}")
                    self.status.set("Proceso cancelado. Los Shorts terminados se conservaron.")
                    self.finish()
                elif event[0] == "error":
                    self.status.set("Ocurrió un error.")
                    self.finish()
                    messagebox.showerror("AutoShort", event[1])
        except queue.Empty:
            pass
        self.root.after(150, self.poll_events)

    def finish(self):
        self.start_button.configure(state="normal" if self.cut_plan else "disabled")
        self.plan_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")

    def open_output(self):
        path = Path(self.output.get().strip()) if self.output.get().strip() else None
        if path and path.exists():
            os.startfile(str(path))
        else:
            messagebox.showinfo("AutoShort", "La carpeta de salida todavía no existe.")


def main():
    root = tk.Tk()
    AutoShortApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
