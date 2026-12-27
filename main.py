import os
import math
import shutil
import subprocess
import threading
import queue
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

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
        raise RuntimeError((result.stderr or result.stdout or "Error desconocido")[-2500:])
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


def safe_stem(path):
    name = Path(path).stem
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:80] or "video"


def make_video_filter(output_format, resolution, mirror, zoom, glitch, interval):
    filters = []
    if output_format == "vertical":
        height = int(resolution)
        width = round(height * 9 / 16)
        filters.append(
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1"
        )
    if mirror:
        filters.append("hflip")

    if zoom:
        # Zoom breve al inicio de cada intervalo, con salida estable a 25 fps.
        frames = max(1, int(interval * 25))
        zoom_frames = 18
        filters.append(
            f"zoompan=z='if(lt(mod(on,{frames}),{zoom_frames}),1.12,1)':"
            f"d=1:s={width if output_format == 'vertical' else 'iw'}x"
            f"{height if output_format == 'vertical' else 'ih'}:fps=25"
        )

    if glitch:
        # Destello de aberración cromática muy breve en cada intervalo.
        parts = []
        for start in range(5, 3600, interval):
            parts.append(f"between(t,{start},{start + 0.16})")
        if parts:
            enable = "+".join(parts)
            filters.append(f"rgbashift=rh=5:rv=0:bh=-5:bv=0:enable='{enable}'")

    return ",".join(filters) if filters else None


class AutoShortApp:
    def __init__(self, root):
        self.root = root
        root.title("AutoShort")
        root.geometry("760x760")
        root.minsize(680, 680)
        root.configure(bg="#f4f6f8")

        self.video = tk.StringVar()
        self.output = tk.StringVar()
        self.duration = tk.StringVar(value="60")
        self.resolution = tk.StringVar(value="1080")
        self.output_format = tk.StringVar(value="vertical")
        self.mirror = tk.BooleanVar(value=True)
        self.zoom = tk.BooleanVar(value=True)
        self.glitch = tk.BooleanVar(value=True)
        self.effect_interval = tk.StringVar(value="15")
        self.status = tk.StringVar(value="Selecciona un vídeo para comenzar.")
        self.detail = tk.StringVar(value="Listo")
        self.progress_value = tk.DoubleVar(value=0)

        self.events = queue.Queue()
        self.worker = None
        self.cancel_requested = False
        self.current_process = None
        self.ffmpeg = find_executable("ffmpeg")
        self.ffprobe = find_executable("ffprobe")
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
        style.configure("Title.TLabel", font=("Segoe UI", 23, "bold"),
                        foreground="#172033")
        style.configure("CardTitle.TLabel", background="white",
                        font=("Segoe UI", 11, "bold"))
        style.configure("TButton", font=("Segoe UI", 10), padding=(11, 7))
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"),
                        padding=(14, 9))
        style.configure("Horizontal.TProgressbar", thickness=14)

        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="AutoShort", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text="Corta vídeos y aplica efectos visuales automáticamente",
                  foreground="#64748b").pack(anchor="w", pady=(0, 14))

        card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="1. Vídeo de entrada", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 8))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.video).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Seleccionar vídeo", command=self.choose_video).pack(side="left", padx=(8, 0))

        card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="2. Configuración de Shorts", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 8))
        grid = ttk.Frame(card, style="Card.TFrame")
        grid.pack(fill="x")
        ttk.Label(grid, text="Duración", background="white").grid(row=0, column=0, sticky="w", pady=5)
        ttk.Combobox(grid, textvariable=self.duration, state="readonly",
                     values=("15", "30", "60", "90"), width=10).grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="segundos", background="white", foreground="#64748b").grid(row=0, column=2, padx=8)
        ttk.Label(grid, text="Formato", background="white").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Combobox(grid, textvariable=self.output_format, state="readonly",
                     values=("vertical", "original"), width=10).grid(row=1, column=1, sticky="w")
        ttk.Label(grid, text="Resolución vertical", background="white").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Combobox(grid, textvariable=self.resolution, state="readonly",
                     values=("720", "1080"), width=10).grid(row=2, column=1, sticky="w")
        ttk.Label(grid, text="720p o 1080p", background="white", foreground="#64748b").grid(row=2, column=2, padx=8)

        card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="3. Efectos visuales", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 8))
        ttk.Checkbutton(card, text="Efecto espejo horizontal", variable=self.mirror).pack(anchor="w", pady=2)
        ttk.Checkbutton(card, text="Zoom dinámico periódico", variable=self.zoom).pack(anchor="w", pady=2)
        ttk.Checkbutton(card, text="Glitch / aberración cromática breve", variable=self.glitch).pack(anchor="w", pady=2)
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x", pady=(7, 0))
        ttk.Label(row, text="Frecuencia de efectos:", background="white").pack(side="left")
        ttk.Combobox(row, textvariable=self.effect_interval, state="readonly",
                     values=("10", "15", "20", "30"), width=8).pack(side="left", padx=8)
        ttk.Label(row, text="segundos", background="white", foreground="#64748b").pack(side="left")
        ttk.Label(card, text="Los efectos se aplican al vídeo; el audio original se conserva sin cambios.",
                  background="white", foreground="#64748b", wraplength=650).pack(anchor="w", pady=(8, 0))

        card = ttk.Frame(outer, style="Card.TFrame", padding=15)
        card.pack(fill="x", pady=(0, 10))
        ttk.Label(card, text="4. Carpeta de destino", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 8))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.output).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Elegir carpeta", command=self.choose_output).pack(side="left", padx=(8, 0))

        row = ttk.Frame(outer)
        row.pack(fill="x", pady=5)
        self.start_button = ttk.Button(row, text="Generar Shorts", style="Accent.TButton", command=self.start)
        self.start_button.pack(side="left")
        self.cancel_button = ttk.Button(row, text="Cancelar", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        ttk.Button(row, text="Abrir salida", command=self.open_output).pack(side="right")
        ttk.Progressbar(outer, variable=self.progress_value, maximum=100).pack(fill="x", pady=7)
        ttk.Label(outer, textvariable=self.status, wraplength=700).pack(anchor="w")
        ttk.Label(outer, textvariable=self.detail, foreground="#64748b").pack(anchor="w", pady=(4, 0))
        ttk.Label(outer, text="Procesamiento local. El audio original se mantiene.",
                  foreground="#64748b").pack(anchor="w", side="bottom", pady=(12, 0))

    def check_tools(self):
        if not self.ffmpeg or not self.ffprobe:
            self.status.set("No se encontró FFmpeg y/o FFprobe. Revisa LEEME.txt.")
        else:
            self.status.set("FFmpeg y FFprobe detectados. Selecciona un vídeo.")

    def choose_video(self):
        path = filedialog.askopenfilename(
            filetypes=[("Vídeos", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"), ("Todos", "*.*")]
        )
        if path:
            self.video.set(path)
            if not self.output.get():
                self.output.set(str(Path(path).parent / "AutoShort_Output"))

    def choose_output(self):
        path = filedialog.askdirectory()
        if path:
            self.output.set(path)

    def start(self):
        if self.worker and self.worker.is_alive():
            return
        video = Path(self.video.get().strip().strip('"'))
        output = Path(self.output.get().strip().strip('"')) if self.output.get().strip() else video.parent / "AutoShort_Output"
        if not self.ffmpeg or not self.ffprobe:
            messagebox.showerror("Falta FFmpeg", "Instala FFmpeg y FFprobe y vuelve a abrir AutoShort.")
            return
        if not video.is_file() or video.suffix.lower() not in VIDEO_EXTENSIONS:
            messagebox.showerror("Vídeo no válido", "Selecciona un archivo de vídeo compatible.")
            return
        try:
            seconds = int(self.duration.get())
            interval = int(self.effect_interval.get())
        except ValueError:
            messagebox.showerror("Configuración", "Revisa la duración y la frecuencia de efectos.")
            return
        self.output.set(str(output))
        self.cancel_requested = False
        self.progress_value.set(0)
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status.set("Analizando el vídeo...")
        self.worker = threading.Thread(
            target=self.process_worker,
            args=(video, output, seconds, self.output_format.get(), self.resolution.get(),
                  self.mirror.get(), self.zoom.get(), self.glitch.get(), interval),
            daemon=True
        )
        self.worker.start()

    def process_worker(self, video, output, seconds, output_format, resolution,
                       mirror, zoom, glitch, interval):
        try:
            duration = probe_duration(self.ffprobe, video)
            total = math.ceil(duration / seconds)
            output.mkdir(parents=True, exist_ok=True)
            stem = safe_stem(video)
            for index in range(total):
                if self.cancel_requested:
                    self.events.put(("cancelled",))
                    return
                start = index * seconds
                clip_duration = min(seconds, duration - start)
                destination = output / f"{stem}_short_{index + 1:03d}.mp4"
                command = [self.ffmpeg, "-hide_banner", "-y", "-ss", f"{start:.3f}",
                           "-i", str(video), "-t", f"{clip_duration:.3f}",
                           "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
                vf = make_video_filter(output_format, resolution, mirror, zoom, glitch, interval)
                if vf:
                    command += ["-vf", vf]
                command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                            "-movflags", "+faststart", str(destination)]
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE, text=True,
                                           encoding="utf-8", errors="replace",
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
                    raise RuntimeError((stderr or "FFmpeg no pudo procesar el vídeo.")[-2500:])
                self.events.put(("progress", (index + 1) / total * 100, index + 1, total, destination.name))
            self.events.put(("done", str(output), total))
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
                if event[0] == "progress":
                    _, percent, current, total, filename = event
                    self.progress_value.set(percent)
                    self.status.set(f"Procesando Short {current} de {total}")
                    self.detail.set(filename)
                elif event[0] == "done":
                    _, folder, total = event
                    self.progress_value.set(100)
                    self.status.set(f"Completado: {total} Shorts generados.")
                    self.detail.set(folder)
                    self.finish()
                    messagebox.showinfo("AutoShort", f"Se generaron {total} Shorts en:\n{folder}")
                elif event[0] == "cancelled":
                    self.status.set("Proceso cancelado. Los Shorts terminados se conservaron.")
                    self.finish()
                elif event[0] == "error":
                    self.status.set("Error durante el procesamiento.")
                    self.finish()
                    messagebox.showerror("Error", event[1])
        except queue.Empty:
            pass
        self.root.after(150, self.poll_events)

    def finish(self):
        self.start_button.configure(state="normal")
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
