import os
import sys
import math
import shutil
import subprocess
import threading
import queue
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_NAME = "AutoShort"
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}


def find_executable(name):
    found = shutil.which(name)
    if found:
        return found

    # Common Windows installation locations
    candidates = [
        Path(r"C:\ffmpeg\bin") / f"{name}.exe",
        Path(r"C:\Program Files\FFmpeg\bin") / f"{name}.exe",
        Path.home() / "ffmpeg" / "bin" / f"{name}.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def run_capture(command):
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Error desconocido").strip()
        raise RuntimeError(detail[-2500:])
    return result.stdout.strip()


def probe_duration(ffprobe, video_path):
    output = run_capture([
        ffprobe, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path)
    ])
    try:
        duration = float(output)
    except ValueError:
        raise RuntimeError("FFprobe no pudo determinar la duración del vídeo.")
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("La duración del vídeo no es válida.")
    return duration


def safe_stem(path):
    name = Path(path).stem
    cleaned = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)
    return cleaned[:80] or "video"


def format_time(seconds):
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class AutoShortApp:
    def __init__(self, root):
        self.root = root
        self.root.title("AutoShort")
        self.root.geometry("720x610")
        self.root.minsize(650, 560)
        self.root.configure(bg="#f4f6f8")

        self.video_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.duration_var = tk.StringVar(value="60")
        self.resolution_var = tk.StringVar(value="1080")
        self.format_var = tk.StringVar(value="vertical")
        self.status_var = tk.StringVar(value="Selecciona un vídeo para comenzar.")
        self.detail_var = tk.StringVar(value="Listo")
        self.progress_var = tk.DoubleVar(value=0)

        self.events = queue.Queue()
        self.worker = None
        self.cancel_requested = False
        self.current_process = None
        self.ffmpeg = find_executable("ffmpeg")
        self.ffprobe = find_executable("ffprobe")

        self._build_ui()
        self._check_tools()
        self.root.after(150, self._poll_events)

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#f4f6f8")
        style.configure("Card.TFrame", background="#ffffff")
        style.configure("TLabel", background="#f4f6f8", foreground="#1f2937", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 23, "bold"), foreground="#172033")
        style.configure("Subtitle.TLabel", font=("Segoe UI", 10), foreground="#64748b")
        style.configure("CardTitle.TLabel", background="#ffffff", font=("Segoe UI", 11, "bold"))
        style.configure("TButton", font=("Segoe UI", 10), padding=(12, 8))
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 10))
        style.configure("TEntry", padding=7)
        style.configure("TCombobox", padding=6)
        style.configure("Horizontal.TProgressbar", thickness=14)

        outer = ttk.Frame(self.root, padding=22)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 16))
        ttk.Label(header, text="AutoShort", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="Divide vídeos largos en Shorts automáticamente",
            style="Subtitle.TLabel"
        ).pack(anchor="w", pady=(2, 0))

        card = ttk.Frame(outer, style="Card.TFrame", padding=18)
        card.pack(fill="x", pady=(0, 12))
        ttk.Label(card, text="1. Vídeo de entrada", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 9))
        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.video_var).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Seleccionar vídeo", command=self._choose_video).pack(side="left", padx=(8, 0))
        self.video_info = ttk.Label(card, text="Formatos: MP4, MKV, MOV, AVI, WEBM y M4V", background="#ffffff", foreground="#64748b")
        self.video_info.pack(anchor="w", pady=(8, 0))

        card2 = ttk.Frame(outer, style="Card.TFrame", padding=18)
        card2.pack(fill="x", pady=(0, 12))
        ttk.Label(card2, text="2. Configuración de los Shorts", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 12))

        grid = ttk.Frame(card2, style="Card.TFrame")
        grid.pack(fill="x")
        ttk.Label(grid, text="Duración de cada Short", background="#ffffff").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=5)
        duration_box = ttk.Combobox(
            grid, textvariable=self.duration_var, state="readonly",
            values=("15", "30", "60", "90"), width=12
        )
        duration_box.grid(row=0, column=1, sticky="w", pady=5)
        ttk.Label(grid, text="segundos", background="#ffffff", foreground="#64748b").grid(row=0, column=2, sticky="w", padx=8)

        ttk.Label(grid, text="Formato de salida", background="#ffffff").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=7)
        format_box = ttk.Combobox(
            grid, textvariable=self.format_var, state="readonly",
            values=("vertical", "original"), width=12
        )
        format_box.grid(row=1, column=1, sticky="w", pady=7)
        ttk.Label(grid, text="Vertical 9:16 o conservar formato original", background="#ffffff", foreground="#64748b").grid(row=1, column=2, sticky="w", padx=8)

        ttk.Label(grid, text="Resolución vertical", background="#ffffff").grid(row=2, column=0, sticky="w", padx=(0, 12), pady=5)
        resolution_box = ttk.Combobox(
            grid, textvariable=self.resolution_var, state="readonly",
            values=("720", "1080"), width=12
        )
        resolution_box.grid(row=2, column=1, sticky="w", pady=5)
        ttk.Label(grid, text="720p o 1080p (solo formato vertical)", background="#ffffff", foreground="#64748b").grid(row=2, column=2, sticky="w", padx=8)

        note = ttk.Label(
            card2,
            text="El modo vertical centra la imagen y puede recortar los lados del vídeo horizontal.",
            background="#ffffff", foreground="#64748b", wraplength=620
        )
        note.pack(anchor="w", pady=(12, 0))

        card3 = ttk.Frame(outer, style="Card.TFrame", padding=18)
        card3.pack(fill="x", pady=(0, 12))
        ttk.Label(card3, text="3. Carpeta de destino", style="CardTitle.TLabel").pack(anchor="w", pady=(0, 9))
        outrow = ttk.Frame(card3, style="Card.TFrame")
        outrow.pack(fill="x")
        ttk.Entry(outrow, textvariable=self.output_var).pack(side="left", fill="x", expand=True)
        ttk.Button(outrow, text="Elegir carpeta", command=self._choose_output).pack(side="left", padx=(8, 0))

        action_row = ttk.Frame(outer)
        action_row.pack(fill="x", pady=(4, 10))
        self.start_button = ttk.Button(action_row, text="Generar Shorts", style="Accent.TButton", command=self._start)
        self.start_button.pack(side="left")
        self.cancel_button = ttk.Button(action_row, text="Cancelar", command=self._cancel, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        self.open_button = ttk.Button(action_row, text="Abrir carpeta de salida", command=self._open_output)
        self.open_button.pack(side="right")

        self.progress = ttk.Progressbar(outer, variable=self.progress_var, maximum=100, mode="determinate")
        self.progress.pack(fill="x", pady=(5, 5))
        ttk.Label(outer, textvariable=self.status_var, wraplength=660).pack(anchor="w")
        ttk.Label(outer, textvariable=self.detail_var, foreground="#64748b").pack(anchor="w", pady=(4, 0))

        footer = ttk.Label(
            outer,
            text="AutoShort procesa los vídeos localmente. No sube tus archivos a Internet.",
            style="Subtitle.TLabel"
        )
        footer.pack(anchor="w", side="bottom", pady=(14, 0))

    def _check_tools(self):
        if not self.ffmpeg or not self.ffprobe:
            missing = []
            if not self.ffmpeg:
                missing.append("FFmpeg")
            if not self.ffprobe:
                missing.append("FFprobe")
            self.status_var.set("Falta instalar o configurar: " + ", ".join(missing) + ".")
            self.detail_var.set("Consulta LEEME.txt dentro del paquete.")
        else:
            self.status_var.set("FFmpeg y FFprobe detectados. Selecciona un vídeo.")
            self.detail_var.set(f"FFmpeg: {self.ffmpeg}")

    def _choose_video(self):
        path = filedialog.askopenfilename(
            title="Seleccionar vídeo",
            filetypes=[
                ("Vídeos", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v"),
                ("Todos los archivos", "*.*")
            ]
        )
        if path:
            self.video_var.set(path)
            if not self.output_var.get():
                self.output_var.set(str(Path(path).parent / "AutoShort_Output"))
            self.video_info.configure(text=f"Seleccionado: {Path(path).name}")

    def _choose_output(self):
        path = filedialog.askdirectory(title="Seleccionar carpeta de destino")
        if path:
            self.output_var.set(path)

    def _validate(self):
        video = Path(self.video_var.get().strip().strip('"'))
        output = Path(self.output_var.get().strip().strip('"')) if self.output_var.get().strip() else None

        if not self.ffmpeg or not self.ffprobe:
            raise ValueError("No se encontró FFmpeg y/o FFprobe. Consulta LEEME.txt.")
        if not video.is_file():
            raise ValueError("Selecciona un archivo de vídeo existente.")
        if video.suffix.lower() not in VIDEO_EXTENSIONS:
            raise ValueError("El formato del vídeo no está en la lista de formatos admitidos.")
        if output is None:
            output = video.parent / "AutoShort_Output"
            self.output_var.set(str(output))
        if output.resolve() == video.parent.resolve() and output.name.lower() == video.name.lower():
            raise ValueError("La carpeta de salida no puede ser el archivo de vídeo.")
        seconds = int(self.duration_var.get())
        if seconds not in (15, 30, 60, 90):
            raise ValueError("Selecciona una duración válida.")
        return video, output, seconds

    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            video, output, seconds = self._validate()
        except Exception as exc:
            messagebox.showerror("No se puede comenzar", str(exc))
            return

        self.cancel_requested = False
        self.progress_var.set(0)
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status_var.set("Analizando el vídeo...")
        self.detail_var.set("No cierres AutoShort mientras procesa.")
        self.worker = threading.Thread(
            target=self._process_worker,
            args=(video, output, seconds, self.format_var.get(), self.resolution_var.get()),
            daemon=True
        )
        self.worker.start()

    def _process_worker(self, video, output, seconds, output_format, resolution):
        try:
            duration = probe_duration(self.ffprobe, video)
            total = math.ceil(duration / seconds)
            output.mkdir(parents=True, exist_ok=True)
            stem = safe_stem(video)
            self.events.put(("status", f"Vídeo: {format_time(duration)} · Se generarán {total} Shorts."))
            for index in range(total):
                if self.cancel_requested:
                    self.events.put(("cancelled", "Proceso cancelado por el usuario."))
                    return
                start = index * seconds
                clip_duration = min(seconds, duration - start)
                destination = output / f"{stem}_short_{index + 1:03d}.mp4"
                command = [
                    self.ffmpeg, "-hide_banner", "-y",
                    "-ss", f"{start:.3f}",
                    "-i", str(video),
                    "-t", f"{clip_duration:.3f}",
                    "-map", "0:v:0",
                    "-map", "0:a:0?",
                    "-sn", "-dn",
                ]

                if output_format == "vertical":
                    height = int(resolution)
                    width = round(height * 9 / 16)
                    # Escala hasta cubrir 9:16 y recorta desde el centro.
                    vf = (
                        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                        f"crop={width}:{height},setsar=1"
                    )
                    command += ["-vf", vf]

                command += [
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "21",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(destination)
                ]

                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                process = subprocess.Popen(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=creationflags
                )
                self.current_process = process
                _, stderr = process.communicate()
                self.current_process = None

                if self.cancel_requested:
                    try:
                        destination.unlink(missing_ok=True)
                    except Exception:
                        pass
                    self.events.put(("cancelled", "Proceso cancelado por el usuario."))
                    return

                if process.returncode != 0:
                    try:
                        destination.unlink(missing_ok=True)
                    except Exception:
                        pass
                    raise RuntimeError((stderr or "FFmpeg no pudo procesar el fragmento.")[-2500:])

                percent = ((index + 1) / total) * 100
                self.events.put(("progress", percent, index + 1, total, destination.name))

            self.events.put(("done", str(output), total))
        except Exception as exc:
            self.events.put(("error", str(exc)))

    def _cancel(self):
        self.cancel_requested = True
        process = self.current_process
        if process and process.poll() is None:
            try:
                process.terminate()
            except Exception:
                pass
        self.status_var.set("Cancelando...")

    def _poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "status":
                    self.status_var.set(event[1])
                elif kind == "progress":
                    _, percent, current, total, filename = event
                    self.progress_var.set(percent)
                    self.status_var.set(f"Procesando Short {current} de {total}")
                    self.detail_var.set(filename)
                elif kind == "done":
                    _, output, total = event
                    self.progress_var.set(100)
                    self.status_var.set(f"¡Listo! Se generaron {total} Shorts.")
                    self.detail_var.set(output)
                    self._finish_buttons()
                    messagebox.showinfo("AutoShort", f"Se generaron {total} Shorts en:\n{output}")
                elif kind == "cancelled":
                    self.status_var.set(event[1])
                    self.detail_var.set("Los fragmentos completados se conservaron.")
                    self._finish_buttons()
                elif kind == "error":
                    self.status_var.set("Ocurrió un error durante el procesamiento.")
                    self.detail_var.set("Consulta el mensaje para conocer el detalle.")
                    self._finish_buttons()
                    messagebox.showerror("Error de procesamiento", event[1])
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _finish_buttons(self):
        self.start_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")

    def _open_output(self):
        path_text = self.output_var.get().strip()
        if not path_text:
            messagebox.showinfo("AutoShort", "Primero selecciona una carpeta de salida.")
            return
        path = Path(path_text)
        if path.exists():
            os.startfile(str(path))
        else:
            messagebox.showinfo("AutoShort", "La carpeta todavía no existe. Genera los Shorts primero.")


def main():
    root = tk.Tk()
    AutoShortApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
