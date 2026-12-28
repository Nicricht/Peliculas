"""Tkinter dialog for the music editor; the existing batch workflow is untouched."""
from pathlib import Path
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from cool_edit import Options, Runner, export_edit


def open_editor(app):
    if not app.ffmpeg or not app.ffprobe:
        messagebox.showerror("FFmpeg","Instala FFmpeg y FFprobe antes de continuar.",parent=app.root)
        return
    win=tk.Toplevel(app.root)
    win.title("AutoShort · Edición musical")
    win.transient(app.root)
    win.grab_set()
    panel=ttk.Frame(win,padding=16)
    panel.pack(fill="both",expand=True)
    panel.columnconfigure(1,weight=1)
    win.minsize(700,520)
    source=app.video.get().strip().strip('"')
    default_dir=Path(app.output.get() or (Path(source).parent/"AutoShort_Output" if source else Path.home()))
    values={
        "video":tk.StringVar(value=source),"music":tk.StringVar(),
        "output":tk.StringVar(value=str(default_dir/"cool_edit.mp4")),
        "mode":tk.StringVar(value="Híbrido"),"license":tk.StringVar(),
        "duration":tk.StringVar(value="15"),"fps":tk.StringVar(value="30"),
        "resolution":tk.StringVar(value="1080"),"intensity":tk.StringVar(value="Equilibrada"),
        "video_start":tk.StringVar(value="0"),"music_start":tk.StringVar(value="0"),
        "title":tk.StringVar(),"subtitles":tk.StringVar(),"volume":tk.StringVar(value="18"),
        "quality":tk.StringVar(value="Rápido"),
    }
    def pick(key,save=False):
        if save:
            path=filedialog.asksaveasfilename(parent=win,defaultextension=".mp4",filetypes=[("MP4","*.mp4")])
        else:
            types={"video":[("Vídeos","*.mp4 *.mkv *.mov *.avi *.webm *.m4v")],
                   "music":[("Audio","*.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus")],
                   "subtitles":[("Subtítulos SRT","*.srt")]}[key]
            path=filedialog.askopenfilename(parent=win,filetypes=types+[("Todos","*.*")])
        if path: values[key].set(path)
    inputs=[]
    def field(row,label,key,choices=None,select=False,save=False):
        ttk.Label(panel,text=label).grid(row=row,column=0,sticky="w",pady=3,padx=(0,12))
        widget=(ttk.Combobox(panel,textvariable=values[key],values=choices,state="readonly")
                if choices else ttk.Entry(panel,textvariable=values[key]))
        widget.grid(row=row,column=1,sticky="ew",pady=3)
        inputs.append((widget,"readonly" if choices else "normal"))
        if select:
            button=ttk.Button(panel,text="Examinar",command=lambda:pick(key,save))
            button.grid(row=row,column=2,padx=(8,0))
            inputs.append((button,"normal"))
        return widget
    field(0,"Estilo","mode",("Híbrido","Cool Edit","Conversacional"))
    field(1,"Vídeo","video",select=True)
    field(2,"Música local","music",select=True)
    field(3,"Archivo de salida","output",select=True,save=True)
    field(4,"Licencia o autorización","license")
    field(5,"Duración objetivo (s)","duration",("5","10","15","20","30","45","60"))
    field(6,"Fotogramas por segundo","fps",("30","60"))
    field(7,"Resolución vertical","resolution",("1080","720"))
    field(8,"Intensidad Cool Edit","intensity",("Suave","Equilibrada","Intensa"))
    field(9,"Inicio del vídeo (s)","video_start")
    field(10,"Inicio de música (s)","music_start")
    field(11,"Título (Cool Edit / Híbrido)","title")
    field(12,"SRT (diálogo, opcional)","subtitles",select=True)
    field(13,"Volumen música durante diálogo (%)","volume",("5","10","18","25","35"))
    field(14,"Calidad","quality",("Muy rápido","Rápido","Equilibrado","Profesional"))
    status=tk.StringVar(value="Híbrido conserva la conversación y sincroniza efectos con la música.")
    ttk.Label(panel,textvariable=status,wraplength=620).grid(row=15,column=0,columnspan=3,sticky="w",pady=(8,4))
    bar=ttk.Progressbar(panel,mode="indeterminate")
    bar.grid(row=16,column=0,columnspan=3,sticky="ew")
    actions=ttk.Frame(panel); actions.grid(row=17,column=0,columnspan=3,sticky="ew",pady=(10,0))
    events=queue.Queue()
    cancel=threading.Event()
    busy=False
    closing=False
    output_path=None
    def start():
        nonlocal busy,output_path
        if busy: return
        try:
            data={key:var.get().strip() for key,var in values.items()}
            if not all(data[k] for k in ("video","music","output","license")):
                raise ValueError("Completa vídeo, música, salida y licencia.")
            opt=Options(duration=float(data["duration"]),fps=int(data["fps"]),resolution=data["resolution"],
                intensity=data["intensity"],video_start=float(data["video_start"]),music_start=float(data["music_start"]),
                license_note=data["license"],title=data["title"] if data["mode"]!="Conversacional" else "",
                music_volume=float(data["volume"])/100,mode=data["mode"],
                subtitles=data["subtitles"] if data["mode"]!="Cool Edit" else "",quality=data["quality"])
            opt.validate()
            output_path=Path(data["output"]).resolve()
            if opt.mode in ("Cool Edit","Híbrido"):
                from cool_edit import numpy
                numpy()
            if output_path.exists() or output_path.with_suffix(".edit.json").exists():
                raise ValueError("Elige un archivo de salida nuevo para conservar las versiones anteriores.")
        except Exception as exc:
            messagebox.showerror("Configuración",str(exc),parent=win)
            return
        cancel.clear()
        busy=True
        for widget,_ in inputs: widget.configure(state="disabled")
        generate.configure(state="disabled")
        play.configure(state="disabled")
        stop.configure(state="normal")
        bar.start(12)
        status.set("Preparando edición local…")
        def worker():
            try:
                report=export_edit(app.ffmpeg,app.ffprobe,data["video"],data["music"],output_path,opt,
                                   Runner(cancel),lambda s:events.put(("status",s)))
                events.put(("done",report))
            except InterruptedError: events.put(("cancelled",None))
            except Exception as exc: events.put(("error",str(exc)))
        threading.Thread(target=worker,daemon=True).start()
    def request_cancel():
        cancel.set()
        status.set("Cancelando…")
    def close():
        nonlocal closing
        if busy:
            closing=True
            request_cancel()
        else:
            win.destroy()
    def open_result():
        if output_path and output_path.exists():
            try: os.startfile(str(output_path))
            except (AttributeError,OSError): messagebox.showinfo("Resultado",str(output_path),parent=win)
    generate=ttk.Button(actions,text="GENERAR EDIT",command=start); generate.pack(side="left")
    stop=ttk.Button(actions,text="Cancelar",command=request_cancel,state="disabled"); stop.pack(side="left",padx=8)
    play=ttk.Button(actions,text="Abrir resultado",command=open_result,state="disabled"); play.pack(side="left")
    ttk.Button(actions,text="Cerrar",command=close).pack(side="right")
    def poll():
        nonlocal busy
        try:
            while True:
                kind,value=events.get_nowait()
                if kind=="status":
                    status.set(value)
                    continue
                busy=False
                bar.stop()
                for widget,state in inputs: widget.configure(state=state)
                generate.configure(state="normal")
                stop.configure(state="disabled")
                if closing:
                    win.destroy()
                    return
                if kind=="done":
                    status.set(f"Edit verificado · {value['duration']:.2f} s · {value['verified_format']['fps']} FPS"
                               +(f" · {value['bpm']:.1f} BPM · {len(value.get('shots',value.get('accents',[])))} acentos/planos" if "bpm" in value else ""))
                    play.configure(state="normal")
                elif kind=="cancelled": status.set("Edición cancelada; no se publicó ningún archivo parcial.")
                else:
                    status.set("No se pudo completar la edición.")
                    messagebox.showerror("Error de edición",value,parent=win)
        except queue.Empty:
            win.after(100,poll)
    win.protocol("WM_DELETE_WINDOW",close)
    win.after(100,poll)
