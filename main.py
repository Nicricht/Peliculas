import os
import math
import re
import json
import shutil
import statistics
from bisect import bisect_left, bisect_right
import subprocess
import threading
import queue
import tempfile
from pathlib import Path
from dataclasses import dataclass
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SFX_ASSET = Path(__file__).resolve().parent / "assets" / "cinematic_effects.flac"
RENDER_VERSION = 21


def find_executable(name):
    found = shutil.which(name)
    if found:
        return found
    for folder in (Path(r"C:\ffmpeg\bin"), Path(r"C:\Program Files\FFmpeg\bin"),
                   Path.home() / "ffmpeg" / "bin"):
        candidate = folder / (name + ".exe")
        if candidate.exists():
            return str(candidate)
    return None



def run_capture(command):
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", creationflags=FLAGS)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "Error desconocido")[-3000:])
    return result.stdout.strip()


def probe_media(ffprobe, video):
    data = json.loads(run_capture([ffprobe, "-v", "error", "-show_streams",
                                  "-show_format", "-of", "json", str(video)]))
    streams = data["streams"]
    v = next((s for s in streams if s["codec_type"] == "video" and
              not s.get("disposition", {}).get("attached_pic")), None)
    if not v:
        raise ValueError("No se encontró una pista de vídeo.")
    duration = float(data["format"]["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Duración inválida.")
    width, height = int(v["width"]), int(v["height"])
    rotation = next((s.get("rotation", 0) for s in v.get("side_data_list", [])
                     if "rotation" in s), 0)
    if abs(int(rotation)) % 180 == 90:
        width, height = height, width
    try:
        n, d = map(int, v["avg_frame_rate"].split("/"))
        fps = n / d
        if not 1 <= fps <= 120:
            raise ValueError
        rate = f"{n}/{d}"
    except (KeyError, ValueError, ZeroDivisionError):
        rate = "30"
    return {"duration": duration, "width": width, "height": height,
            "fps": rate, "video_index": v["index"],
            "color_transfer": v.get("color_transfer"),
            "audio": any(s["codec_type"] == "audio" for s in streams)}


def probe_duration(ffprobe, video):
    return probe_media(ffprobe, video)["duration"]


def analyze_signals(ffmpeg, video, info, audio=False, threshold=0.30):
    """Analyse at small resolution; EBU R128 is a loudness proxy, not relevance."""
    command = [ffmpeg, "-hide_banner", "-nostats", "-i", str(video),
               "-map", f"0:{info['video_index']}", "-vf",
               f"scale=320:-2,select='gt(scene,{threshold})',showinfo",
               "-sn", "-dn"]
    if audio and info["audio"]:
        command += ["-map", "0:a:0", "-af", "ebur128"]
    else:
        command += ["-an"]
    command += ["-f", "null", "-"]
    # Read incremental logs, retaining only timestamps and one loudness sample/sec.
    scenes, levels = [], {}
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as error:
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", errors="replace",
                              creationflags=FLAGS) as process:
            for line in process.stderr:
                m = re.search(r"pts_time:([\d.]+)", line)
                if m and 0 < float(m[1]) < info["duration"]:
                    scenes.append(float(m[1]))
                m = re.search(r"t:\s*([\d.]+).*?M:\s*(-?[\d.]+)", line)
                if m:
                    t, level = int(float(m[1])), float(m[2])
                    if -100 < level < 10:
                        levels[t] = max(level, levels.get(t, -100))
                if "Error" in line or "Invalid" in line:
                    error.write(line)
            if process.wait():
                error.seek(0)
                raise RuntimeError("Falló el análisis FFmpeg: " + error.read()[-2000:])
    return sorted(set(scenes)), levels



def detect_audio_pauses(ffmpeg, video, duration, noise_db=-32, min_silence=0.55, start_at=None):
    """Detect low-energy intervals with FFmpeg silencedetect.
    This detects acoustic silence, not speech: background music can hide pauses.
    """
    if duration <= 0 or min_silence <= 0:
        raise ValueError("Duración o pausa mínima inválida.")
    command = [
        ffmpeg, "-hide_banner", "-nostats",
        *(["-ss", str(start_at)] if start_at is not None else []), "-i", str(video),
        *(["-t", str(duration)] if start_at is not None else []), "-vn", "-sn", "-dn", "-af",
        f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-f", "null", "-"
    ]
    pauses = []
    start = None
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace",
                          creationflags=FLAGS) as process:
        for line in process.stderr:
            match = re.search(r"silence_start:\s*([0-9.]+)", line)
            if match:
                start = max(0.0, float(match.group(1)))
            match = re.search(r"silence_end:\s*([0-9.]+)", line)
            if match and start is not None:
                end = min(duration, float(match.group(1)))
                if end > start:
                    pauses.append((start, end))
                start = None
        code = process.wait()
        if code:
            raise RuntimeError("FFmpeg no pudo analizar las pausas del audio.")
    if start is not None and duration > start:
        pauses.append((start, duration))
    return pauses


def build_keep_intervals(duration, pauses, min_silence=1.0, keep_silence=0.25, margin=0.0):
    """Keep synchronized A/V intervals, trimming only the middle of long acoustic silences."""
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Duración inválida.")
    if min_silence <= 0 or keep_silence < 0 or margin < 0:
        raise ValueError("Parámetros de silencio inválidos.")
    intervals=[]
    cursor=0.0
    for raw_start,raw_end in sorted(pauses or []):
        start=max(0.0,min(duration,float(raw_start)))
        end=max(0.0,min(duration,float(raw_end)))
        if end <= start or start < cursor or end-start < min_silence:
            continue
        # Conserva un margen junto a cada intervención y una pausa natural.
        leading_end=min(end,start+margin+keep_silence)
        trailing_start=max(leading_end,end-margin)
        if leading_end > cursor:
            intervals.append((cursor,leading_end))
        cursor=trailing_start
    if duration > cursor:
        intervals.append((cursor,duration))
    return [(a,b) for a,b in intervals if b-a > 0.01] or [(0.0,duration)]


def align_intervals_to_frames(intervals, fps):
    """Snap paired audio/video edit points to the source video frame grid."""
    try:
        numerator, denominator = map(int, str(fps).split("/"))
        rate = numerator / denominator
        if rate <= 0:
            return intervals
    except (ValueError, ZeroDivisionError):
        return intervals
    aligned=[]
    for start,end in intervals:
        a=max(0.0,round(start*rate)/rate)
        b=max(a,round(end*rate)/rate)
        if b-a > 0.01:
            aligned.append((a,b))
    return aligned

def kept_duration(intervals):
    return sum(end-start for start,end in intervals)

def build_dialogue_cut_plan(duration, target_seconds, pauses, tolerance=15,
                            min_segment=8, min_pause=0.5):
    """Cut only inside detected pauses; prefer target duration but never force a speech cut.
    If no safe pause exists, keep the remaining dialogue together.
    """
    if not math.isfinite(duration) or duration <= 0 or target_seconds <= 0:
        raise ValueError("Duración inválida.")
    if tolerance < 0 or min_segment <= 0 or min_pause <= 0:
        raise ValueError("Tolerancia, duración mínima o pausa mínima inválida.")
    valid = sorted(
        (max(0.0, float(a)), min(duration, float(b)))
        for a, b in pauses
        if math.isfinite(float(a)) and math.isfinite(float(b))
        and b > a and b-a >= min_pause
    )
    bounds = [0.0]
    cursor = 0.0
    while duration - cursor > target_seconds:
        target = cursor + target_seconds
        candidates = []
        for a, b in valid:
            cut = (a+b)/2
            if cut < cursor + min_segment or cut >= duration - 2:
                continue
            if abs(cut-target) <= tolerance:
                candidates.append((abs(cut-target), cut))
        if candidates:
            cut = min(candidates)[1]
        else:
            later = [(a+b)/2 for a,b in valid
                     if (a+b)/2 > target+tolerance
                     and (a+b)/2 >= cursor+min_segment
                     and (a+b)/2 < duration-2]
            if not later:
                break
            cut = min(later)
        if cut <= cursor:
            break
        bounds.append(cut)
        cursor = cut
    bounds.append(duration)
    return [(a,b) for a,b in zip(bounds,bounds[1:]) if b-a > 0.05]

def adaptive_scenes(video):
    try:
        from scenedetect import detect, AdaptiveDetector
    except ImportError as exc:
        raise RuntimeError("Instala el detector opcional: py -m pip install scenedetect opencv-python") from exc
    scenes = detect(str(video), AdaptiveDetector())
    return [start.get_seconds() for start, _ in scenes if start.get_seconds() > 0]


def build_cut_plan(duration, target_seconds, mode="fixed", scene_times=None, tolerance=8):
    """Complete chronological coverage, without gaps or discarded tail."""
    if not math.isfinite(duration) or duration <= 0 or target_seconds <= 0:
        raise ValueError("Duración inválida.")
    scenes = sorted(t for t in (scene_times or []) if 0 < t < duration)
    bounds = [0.0]
    while bounds[-1] + target_seconds < duration:
        cursor = bounds[-1]
        target = cursor + target_seconds
        lo = bisect_left(scenes, max(target-tolerance, cursor+target_seconds*.65))
        hi = bisect_right(scenes, min(target+tolerance, duration-1))
        candidates = scenes[lo:hi]
        chosen = min(candidates, key=lambda t: abs(t-target)) if mode != "fixed" and candidates else target
        if duration-chosen < min(5, target_seconds*.2):
            break
        bounds.append(chosen)
    bounds.append(duration)
    return list(zip(bounds, bounds[1:]))


def build_highlights(duration, target, scenes, levels, limit):
    """Rank non-overlapping windows using scene density and relative loudness."""
    if duration <= target:
        return [(0.0, duration)]
    baseline = statistics.median(levels.values()) if levels else -40
    # Candidate windows at regular intervals and near scene boundaries.
    step = max(1, target / 2)
    starts = {0.0, duration-target}
    starts.update(min(i*step, duration-target) for i in range(int(duration/step)+1))
    starts.update(min(max(0, t-target*.2), duration-target) for t in scenes)
    scenes = sorted(scenes)
    level_times = sorted(levels)
    scored = []
    for start in sorted(starts):
        end = start + target
        count = bisect_left(scenes,end)-bisect_left(scenes,start)
        peak_times = level_times[bisect_left(level_times,start):bisect_left(level_times,end)]
        peaks = [max(0, levels[t]-baseline) for t in peak_times]
        peak_score = min(1, sum(sorted(peaks, reverse=True)[:3]) / 30)
        visual = min(1, count / max(2, target/5))
        score = .6*visual + .4*peak_score
        scored.append((score, start, end))
    picked = []
    for _, start, end in sorted(scored, key=lambda row: (-row[0], row[1])):
        if all(end <= a or start >= b for a,b in picked):
            picked.append((start,end))
            if len(picked) >= limit:
                break
    return sorted(picked)


def export_session_data(video, plan, settings):
    """Stable session identity used to decide whether existing Shorts are reusable."""
    source_stat=video.stat()
    return {
        "render_version": RENDER_VERSION,
        "source": str(video.resolve()),
        "source_size": source_stat.st_size,
        "source_mtime_ns": source_stat.st_mtime_ns,
        "plan": [[round(a,6),round(b,6)] for a,b in plan],
        "settings": settings.__dict__,
    }

def export_manifest_path(video, output):
    return output / ("." + safe_stem(video) + "_autoshort_session.json")

def matching_export_session(video, output, plan, settings):
    manifest=export_manifest_path(video,output)
    try:
        previous=json.loads(manifest.read_text(encoding="utf-8"))
        return isinstance(previous, dict) and previous.get("session") == export_session_data(video,plan,settings)
    except (OSError,ValueError,TypeError):
        return False

def safe_stem(path):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in Path(path).stem)[:80] or "video"


def smart_anchors(video, start, end, scene_times):
    """FrameShift-inspired stationary crop per scene, using sparse Haar face detection."""
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("Para encuadre inteligente instala: py -m pip install opencv-python") from exc
    cv2.setNumThreads(2)
    classifier = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if classifier.empty():
        raise RuntimeError("No se encontró el clasificador de rostros de OpenCV.")
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise RuntimeError("OpenCV no pudo abrir el vídeo para el encuadre.")
    bounds = [start] + [t for t in scene_times if start < t < end] + [end]
    anchors = []
    try:
        for a,b in zip(bounds,bounds[1:]):
            centers = []
            for fraction in (.2,.5,.8):
                cap.set(cv2.CAP_PROP_POS_MSEC, (a+(b-a)*fraction)*1000)
                ok, frame = cap.read()
                if not ok:
                    continue
                height,width = frame.shape[:2]
                if width > 480:
                    frame = cv2.resize(frame, (480, max(1, round(height*480/width))))
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                faces = classifier.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=5, minSize=(22,22))
                if len(faces):
                    # Largest face is a cheap proxy for subject prominence, not speaker identity.
                    x,y,w,h = max(faces, key=lambda f: f[2]*f[3])
                    centers.append((x+w/2)/gray.shape[1])
            anchors.append((a-start, statistics.median(centers) if centers else .5))
    finally:
        cap.release()
    return anchors


def dimensions(info, output_format, resolution):
    r = int(resolution)
    if output_format == "vertical":
        return (r, round(r*16/9/2)*2)
    return (max(2, info["width"]//2*2), max(2, info["height"]//2*2))


def effect_times(start, end, interval, scenes):
    """Schedule visual effects on an exact cadence; default cadence is every second."""
    step = max(1, int(interval))
    return [float(t) for t in range(step, int(end-start-0.5)+1, step)]


VISUAL_PROFILES = ("Adaptativo", "Natural", "Profesional", "Cinematográfico", "Dinámico",
                   "Restauración", "Sin mejora")
VISUAL_INTENSITIES = {"Suave": 0.65, "Moderada": 1.0, "Alta": 1.35}


def analyze_visual(ffmpeg, video, info, start, end, cancelled=None):
    """Three native-size frames per segment, no models or full scan.
    Metrics are heuristic; do not infer noise, banding or intentional blur.
    """
    if info.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        return {}
    samples = []
    for fraction in (.2, .5, .8):
        if cancelled and cancelled():
            raise InterruptedError
        timestamp = start + (end-start)*fraction
        command = [ffmpeg, "-v", "error", "-ss", f"{timestamp:.6f}",
                   "-i", str(video), "-map", f"0:{info['video_index']}",
                   "-filter_threads", "2", "-vf",
                   "format=yuv420p,blockdetect,blurdetect,signalstats,metadata=print:file=-",
                   "-frames:v", "1", "-an", "-sn", "-f", "null", "-"]
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace",
                                    creationflags=FLAGS, timeout=20)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode:
            continue
        values = {}
        for line in result.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep and key.startswith("lavfi."):
                try:
                    number = float(value)
                    if math.isfinite(number):
                        values[key.removeprefix("lavfi.")] = number
                except ValueError:
                    pass
        if values:
            samples.append(values)
    return {key: statistics.median([sample[key] for sample in samples if key in sample])
            for key in {k for sample in samples for k in sample}
            if sum(key in sample for sample in samples) >= 2}


def visual_filters(profile, intensity="Moderada", metrics=None, denoise=False,
                   deband=False, hdr=False):
    """Return restoration filters (source resolution) and finishing filters.
    No forced restoration for already clean footage. Thresholds are provisional.
    """
    if profile not in VISUAL_PROFILES:
        raise ValueError("Perfil visual desconocido.")
    if profile == "Sin mejora" or hdr:
        return [], []
    factor = VISUAL_INTENSITIES[intensity]
    metrics = metrics or {}
    restore, finish = [], []
    block = profile == "Restauración" or (
        profile == "Adaptativo" and metrics.get("block", 0) >= 15)
    if block:
        restore.append("deblock=filter=weak:block=8")
    if denoise or profile == "Restauración":
        # Prefer chroma cleaning to preserve skin texture and film grain.
        restore.append(f"hqdn3d={.7*factor:.3f}:{1.5*factor:.3f}:{1.0*factor:.3f}:{2.0*factor:.3f}")
    if deband or profile == "Restauración":
        threshold = .009*factor
        restore.append(f"deband=1thr={threshold:.5f}:2thr={threshold:.5f}:3thr={threshold:.5f}:range=12")
    contrast, saturation, sharpness = {
        "Adaptativo": (1.0, 1.0, .16),
        "Natural": (1.015, 1.015, .18),
        "Profesional": (1.025, 1.02, .20),
        "Cinematográfico": (1.045, 1.035, .20),
        "Dinámico": (1.055, 1.09, .24),
        "Restauración": (1.015, 1.01, .18),
    }[profile]
    if profile == "Adaptativo":
        low = metrics.get("signalstats.YLOW")
        high = metrics.get("signalstats.YHIGH")
        # Gentle contrast only for compressed tonal range without near-black/white clipping.
        if low is not None and high is not None and 32 <= low < high <= 208 and high-low < 100:
            contrast = 1.04
        # Strong soft focus may be deliberate; avoid aggressive sharpening.
        if metrics.get("blur", 0) > 6:
            sharpness = .10
        if block:
            sharpness = min(sharpness, .12)
    if contrast != 1 or saturation != 1:
        finish.append(f"eq=contrast={1+(contrast-1)*factor:.4f}:saturation={1+(saturation-1)*factor:.4f}")
    if profile == "Cinematográfico":
        # Restrained tonal curve: preserve black and white endpoints.
        finish.append(f"curves=all='0/0 0.25/{.25-.012*factor:.4f} 0.75/{.75+.012*factor:.4f} 1/1'")
    finish.append("format=yuv420p")
    finish.append(f"cas=strength={sharpness*factor:.3f}:planes=1")
    return restore, finish


def make_video_filter(info, output_format, resolution, mirror, zoom, glitch,
                      interval, fill_mode, start, end, scenes, anchors=None,
                      denoise=False, deband=False, color=True, visual="Adaptativo",
                      intensity="Moderada", metrics=None, settings_flash=False,
                      settings_hue=False, settings_vignette=False, settings_sharpen=False,
                      dvd_bounce=False, like_heart=True, kinetic_lines=False, legacy_accents=True):
    w,h = dimensions(info, output_format, resolution)
    restore, finish = visual_filters(visual if color else "Sin mejora", intensity,
                                     metrics, denoise, deband,
                                     info.get("color_transfer") in ("smpte2084", "arib-std-b67"))
    filters = ["setpts=PTS-STARTPTS"] + restore
    if output_format == "vertical":
        if fill_mode == "fit":
            filters += [f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos",
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black"]
        else:
            center = ".5"
            if anchors:
                center = f"{anchors[-1][1]:.5f}"
                for (t,x),(next_t,_) in reversed(list(zip(anchors,anchors[1:]))):
                    center = f"if(lt(t,{next_t:.4f}),{x:.5f},{center})"
            filters += [f"scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2:flags=lanczos",
                        f"crop={w}:{h}:x='max(0,min(iw-ow,iw*({center})-ow/2))':y=(ih-oh)/2"]
    else:
        filters.append(f"scale={w}:{h}:flags=lanczos")
    filters.append("setsar=1")
    # Speed up the complete visual stream by 20 percent.
    filters.append("setpts=PTS/1.20")
    if mirror:
        filters.append("hflip")
    times = effect_times(start,end,interval,scenes)
    # Compact periodic expressions keep filter size constant for long videos.
    step = max(1, int(interval))
    periodic = lambda duration, offset=0: (
        f"gte(t,{step})*lt(mod(t-{step-offset},{step}),{duration})"
    )
    if zoom:
        pulse = f"if(gte(in_time,{step})*lt(mod(in_time-{step},{step}),1.2),sin(PI*mod(in_time-{step},{step})/1.2),0)"
        filters.append(f"fps={info['fps']}")
        filters.append(f"zoompan=z='1+0.22*({pulse})':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={w}x{h}:fps={info['fps']}")
    if glitch:
        filters.append(f"rgbashift=rh=12:bh=-12:enable='{periodic(0.22)}'")
    if settings_flash:
        filters.append(f"eq=brightness=0.18:enable='{periodic(0.18)}'")
    if settings_hue:
        filters.append(f"hue=h='18':s=1.08:enable='{periodic(0.70,0.15)}'")
    if settings_vignette:
        filters.append(f"vignette=angle=PI/5:enable='{periodic(1.0)}'")
    if settings_sharpen:
        filters.append(f"unsharp=5:5:0.65:5:5:0.0:enable='{periodic(1.1)}'")
    filters.extend(finish)
    # One clearly visible, alternating cinematic accent on every whole second.
    if output_format == "vertical" and legacy_accents:
        # Even seconds: cyan light streak sweeps across the frame.
        filters.append("drawbox=x='mod(t*iw/0.42,iw)':y=0:w='max(12,iw*0.04)':h=ih:color=0x00D9FF@0.82:t=fill:enable='gte(t,1)*lt(mod(t,2),0.42)'")
        # Odd seconds: brief warm cinematic impact flash, alternating with the streak.
        filters.append("drawbox=x=0:y=0:w=iw:h=ih:color=0xFFB347@0.30:t=fill:enable='gte(t,1)*gte(mod(t,2),1)*lt(mod(t,2),1.14)'")
        # A thin moving scanline adds kinetic texture without obscuring faces.
        filters.append("drawbox=x=0:y='mod(t*ih*1.8,ih)':w=iw:h='max(2,ih*0.003)':color=white@0.42:t=fill:enable='gte(t,1)*lt(mod(t,2),0.16)'")
    if kinetic_lines and output_format == "vertical":
        # Edge accents in short bursts; keep the middle of the image clear.
        beat = "gte(t,1)*lt(mod(t,3),0.48)"
        for x, y in (("iw*0.045", "ih*0.13"), ("iw*0.84", "ih*0.13"),
                     ("iw*0.045", "ih*0.79"), ("iw*0.84", "ih*0.79")):
            filters.append(f"drawbox=x={x}:y={y}:w=iw*0.11:h=ih*0.003:color=0xD9F6FF@0.85:t=fill:enable='{beat}'")
            filters.append(f"drawbox=x={x}:y={y}:w=iw*0.005:h=ih*0.035:color=0xD9F6FF@0.85:t=fill:enable='{beat}'")
        for i in range(5):
            x = f"iw*{0.04+i*0.022:.3f}"
            filters.append(f"drawbox=x={x}:y=ih*{0.72-i*0.018:.3f}:w=iw*0.012:h=ih*0.004:color=0x8EEBFF@0.7:t=fill:enable='gte(t,1)*lt(mod(t+{i*0.045:.3f},3),0.28)'")
    if like_heart and output_format == "vertical":
        # Floating heart only: transparent background, no label. Pop/bounce three times per Short.
        symbol_fonts = [
            Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "seguisym.ttf",
            Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
            Path("C:/Windows/Fonts/seguisym.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
        symbol_font = next((p for p in symbol_fonts if p.is_file()), None)
        if symbol_font is None:
            raise RuntimeError("No se encontró una fuente compatible para el corazón.")
        symbol_file = str(symbol_font).replace("\\", "/").replace(":", r"\:")
        heart_size = max(54, round(h * 0.105))
        pop_times = (max(0.5, (end-start)*0.25), max(0.5, (end-start)*0.50), max(0.5, (end-start)*0.75))
        for pop in pop_times:
            finish = pop + 0.95
            alpha = f"if(between(t,{pop:.3f},{finish:.3f}),min(1,(t-{pop:.3f})/0.10)*min(1,({finish:.3f}-t)/0.18),0)"
            bounce_y = f"main_h*0.40-abs(sin(PI*(t-{pop:.3f})/0.48)*main_h*0.035)"
            filters.append(
                "drawtext=fontfile='{}':text='♥':fontsize={}:fontcolor=0xFF315B:borderw=2:bordercolor=white@0.9:shadowcolor=black@0.55:shadowx=2:shadowy=3:x='main_w*0.875':y='{}':alpha='{}':enable='between(t,{:.3f},{:.3f})'".format(
                    symbol_file, heart_size, bounce_y, alpha, pop, finish
                )
            )
    if dvd_bounce:
        # AutoShort wordmark, floating directly over the video without a background panel.
        speed = 210.0
        box_w = max(190, round(w * 0.48))
        box_h = max(58, round(h * 0.14))
        span_x = max(1, w - box_w)
        span_y = max(1, h - box_h)
        x_expr = f"({span_x})-abs(mod(t*{speed:.1f},2*{span_x})-{span_x})"
        y_expr = f"({span_y})-abs(mod(t*{speed*.73:.1f},2*{span_y})-{span_y})"
        collisions = f"mod(floor(t*{speed:.1f}/{span_x})+floor(t*{speed*.73:.1f}/{span_y}),6)"
        palette = ("if(eq({n},0),16737792,if(eq({n},1),16763904,if(eq({n},2),65535,if(eq({n},3),65280,if(eq({n},4),16711935,16777215)))))").format(n=collisions)
        color_expr = f"%{{eif\\:{palette}\\:x\\:6}}"
        # Use an explicit font file: font='Arial' invokes Fontconfig and fails
        # on Windows installations where its default config is unavailable.
        font_candidates = [
            Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
            Path("C:/Windows/Fonts/arial.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
        font_path = next((p for p in font_candidates if p.is_file()), None)
        if font_path is None:
            raise RuntimeError("No se encontró una fuente compatible para el logo flotante.")
        fontfile = str(font_path).replace("\\", "/").replace(":", r"\:")
        filters.append("drawtext=fontfile='{}':text='AutoShort':fontsize={}:fontcolor_expr='{}':borderw=2:bordercolor=black@0.42:shadowcolor=black@0.35:shadowx=2:shadowy=2:x='{}':y='{}'".format(fontfile, max(38, round(w * 0.075)), color_expr, x_expr, y_expr))
    return ",".join(filters)


@dataclass(frozen=True)
class Settings:
    output_format: str
    resolution: str
    mirror: bool
    zoom: bool
    glitch: bool
    interval: int
    fill_mode: str
    quality: str = "Equilibrado"
    denoise: bool = False
    deband: bool = False
    normalize_audio: bool = False
    visual: str = "Adaptativo"
    intensity: str = "Moderada"
    effect_flash: bool = False
    effect_hue: bool = False
    effect_vignette: bool = False
    effect_sharpen: bool = False
    remove_silence: bool = True
    silence_min: float = 1.0
    silence_keep: float = 0.25
    silence_noise_db: float = -32.0
    silence_margin: float = 0.08
    silence_review: bool = False
    sound_effects: bool = True
    effect_dvd_bounce: bool = True
    original_pitch: bool = True
    kinetic_lines: bool = True


QUALITY_PROFILES = {
    "Muy rápido": ("ultrafast", 24),
    "Rápido": ("veryfast", 22),
    "Equilibrado": ("fast", 20),
    "Profesional": ("medium", 18),
    "Máxima calidad": ("slow", 16),
}



def pitch_sections(duration):
    """Alternate strong pitch accents every six seconds on the final timeline."""
    sections=[]
    cursor=0.0
    start=.8
    index=0
    while start < duration:
        if start > cursor:
            sections.append((cursor,start,0))
        end=min(duration,start+1.0)
        sections.append((start,end,-5.5 if index%2==0 else 5.5))
        cursor=end
        start+=6.0
        index+=1
    if cursor < duration:
        sections.append((cursor,duration,0))
    return sections


def programme_audio_graph(source, normalize, duration, pitch=False, output="[original]"):
    """Accelerate once, then alter only short sections of the original audio."""
    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    base = f"{source}{fmt},atempo=1.20,apad,atrim=duration={duration:.6f},asetpts=N/SR/TB"
    sections = pitch_sections(duration) if pitch else [(0, duration, 0)]
    tail = f",loudnorm=I=-16:TP=-1.5:LRA=11,{fmt}" if normalize else ""
    tail += f",apad,atrim=duration={duration:.6f},asetpts=N/SR/TB"
    if len(sections) == 1:
        return base + tail + output
    parts = [base + f",asplit={len(sections)}" + "".join(f"[p{i}]" for i in range(len(sections)))]
    for i, (a, b, semitones) in enumerate(sections):
        length = b-a
        chain = f"[p{i}]atrim=start={a:.6f}:end={b:.6f},asetpts=N/SR/TB"
        if semitones:
            rate = round(44100*2**(semitones/12))
            chain += f",asetrate={rate},aresample=44100,atempo={44100/rate:.9f}"
        chain += f",apad,atrim=duration={length:.6f},asetpts=N/SR/TB"
        # Short fades prevent clicks at the intentional changes of pitch.
        fade = min(.012, length/4)
        if i:
            chain += f",afade=t=in:st=0:d={fade:.6f}"
        if i < len(sections)-1:
            chain += f",afade=t=out:st={length-fade:.6f}:d={fade:.6f}"
        parts.append(chain + f"[q{i}]")
    parts.append("".join(f"[q{i}]" for i in range(len(sections))) +
                 f"concat=n={len(sections)}:v=0:a=1" + tail + output)
    return ";".join(parts)


def mixed_audio_graph(source, normalize, duration, pitch=False):
    """The sound asset and its existing repeat/mix remain unchanged."""
    programme = programme_audio_graph(source, normalize, duration, pitch)
    sfx = ("[1:a:0]atrim=start=0:duration=1,asetpts=PTS-STARTPTS,"
           "aloop=loop=-1:size=44100,atrim=duration={:.6f}[sfxloop]").format(duration)
    return (programme + ";" + sfx +
            ";[original][sfxloop]amix=inputs=2:duration=first:"
            "dropout_transition=0:normalize=0,alimiter=limit=0.95:level=0:latency=1[aout]")


def render_command(ffmpeg, video, info, start, end, settings, scenes, destination,
                   anchors=None, metrics=None, compare=False, audio_pauses=None, legacy_accents=True):
    vf = make_video_filter(info, settings.output_format, settings.resolution, settings.mirror,
                           settings.zoom, settings.glitch, settings.interval, settings.fill_mode,
                           start, end, scenes, anchors,
                           settings.denoise, settings.deband, True, settings.visual, settings.intensity, metrics,
                           settings.effect_flash, settings.effect_hue, settings.effect_vignette, settings.effect_sharpen,
                           settings.effect_dvd_bounce, legacy_accents, settings.kinetic_lines, legacy_accents)
    command = [ffmpeg,"-hide_banner","-nostats","-loglevel","error","-y","-ss",f"{start:.6f}","-t",f"{end-start:.6f}","-i",str(video)]
    layered = settings.visual == "Profesional"
    trim_silence = bool(info["audio"] and settings.remove_silence and audio_pauses is not None and not compare)
    intervals = None
    if trim_silence:
        intervals=build_keep_intervals(end-start,audio_pauses,settings.silence_min,settings.silence_keep,settings.silence_margin)
        intervals=align_intervals_to_frames(intervals,info.get('fps','30'))
    # Effects are generated on the FINAL timeline. If silence removal shortens
    # the clip, the SFX source must have that shortened duration too.
    output_audio_duration = (sum(b-a for a,b in intervals) if intervals else end-start) / 1.20
    use_sfx=bool(settings.sound_effects and info["audio"] and not compare and output_audio_duration > 2.0)
    if use_sfx:
        if not SFX_ASSET.is_file():
            raise FileNotFoundError(f"No se encontró el archivo de efectos: {SFX_ASSET}")
        command += ["-stream_loop","-1","-t",f"{output_audio_duration:.6f}","-i",str(SFX_ASSET)]
    audio_in_graph = False
    def audio_graph(source):
        if use_sfx:
            return mixed_audio_graph(source, settings.normalize_audio, output_audio_duration, settings.original_pitch)
        return programme_audio_graph(source, settings.normalize_audio, output_audio_duration,
                                     settings.original_pitch and not compare, "[aout]")
    if trim_silence:
        parts=[]
        for index,(a,b) in enumerate(intervals):
            parts.append("[0:{}]trim=start={:.6f}:end={:.6f},setpts=PTS-STARTPTS[v{}]".format(info.get("video_index"),a,b,index))
            fade=min(0.01,(b-a)/4)
            audio_filter=("atrim=start={:.6f}:end={:.6f},asetpts=PTS-STARTPTS,"
                          "afade=t=in:st=0:d={:.6f},afade=t=out:st={:.6f}:d={:.6f}")
            parts.append("[0:a:0]{}[a{}]".format(
                audio_filter.format(a,b,fade,max(0.0,b-a-fade),fade),index))
        concat_inputs="".join("[v{}][a{}]".format(i,i) for i in range(len(intervals)))
        parts.append("{}concat=n={}:v=1:a=1[vcat][acat]".format(concat_inputs,len(intervals)))
        if layered:
            parts += ["[vcat]split=2[base][detail]",
                      "[detail]gblur=sigma=1.15:steps=2[soft]",
                      "[base][soft]blend=all_expr='clip(A+0.22*(A-B),0,255)'[layered]",
                      "[layered]{}[out]".format(vf)]
        else:
            parts.append("[vcat]{}[out]".format(vf))
        parts.append(audio_graph("[acat]"))
        command += ["-filter_complex_threads","2","-filter_complex",";".join(parts),"-map","[out]","-map","[aout]"]
    elif compare:
        before = make_video_filter(info, settings.output_format, settings.resolution,
                                   settings.mirror, settings.zoom, settings.glitch,
                                   settings.interval, settings.fill_mode, start, end,
                                   scenes, anchors, color=False)
        if layered:
            graph = ("[0:{}]split=3[original][base][detail];".format(info.get("video_index")) +
                     "[detail]gblur=sigma=1.15:steps=2[soft];" +
                     "[base][soft]blend=all_expr='clip(A+0.22*(A-B),0,255)'[layered];" +
                     "[original]{}[left];[layered]{}[right];".format(before,vf) +
                     "[left][right]hstack=inputs=2[out]")
        else:
            graph = ("[0:{}]split=2[original][edited];".format(info.get("video_index")) +
                     "[original]{}[left];[edited]{}[right];".format(before,vf) +
                     "[left][right]hstack=inputs=2[out]")
        command += ["-filter_complex_threads","2","-filter_complex",graph,"-map","[out]"]
    elif layered:
        graph=("[0:{}]split=2[base][detail];".format(info.get("video_index")) +
               "[detail]gblur=sigma=1.15:steps=2[soft];" +
               "[base][soft]blend=all_expr='clip(A+0.22*(A-B),0,255)'[layered];" +
               "[layered]{}[out]".format(vf))
        if info["audio"]:
            graph += ";" + audio_graph("[0:a:0]")
            audio_in_graph = True
        command += ["-filter_complex_threads","2","-filter_complex",graph,
                    "-map","[out]"]
        if audio_in_graph:
            command += ["-map","[aout]"]
    else:
        command += ["-map","0:{}".format(info.get("video_index")),"-filter_threads","2","-vf",vf]
    if not trim_silence and info["audio"] and not audio_in_graph:
        if compare:
            command += ["-map","0:a:0","-af","atempo=1.20"]
        else:
            command += ["-filter_complex_threads","2","-filter_complex",audio_graph("[0:a:0]"),"-map","[aout]"]
    command += ["-sn","-dn","-c:v","libx264","-preset",QUALITY_PROFILES[settings.quality][0],
                "-crf",str(QUALITY_PROFILES[settings.quality][1]),"-pix_fmt","yuv420p","-c:a","aac","-b:a","320k"]
    if use_sfx:
        command += ["-ar","44100","-ac","2"]
    command += ["-t",f"{output_audio_duration:.6f}","-movflags","+faststart","-progress","pipe:1",str(destination)]
    return command

def verify_output(ffprobe, destination, info, settings, expected):
    result = probe_media(ffprobe,destination)
    if (result["width"],result["height"]) != dimensions(info,settings.output_format,settings.resolution):
        raise RuntimeError("Resolución de salida incorrecta.")
    if abs(result["duration"]-expected) > max(.35,expected*.015):
        raise RuntimeError("La duración exportada no coincide con el plan.")
    if info["audio"] and not result["audio"]:
        raise RuntimeError("Se perdió la pista de audio.")
    if info["audio"]:
        streams=json.loads(run_capture([
            ffprobe,"-v","error","-show_entries","stream=codec_type,duration,start_time",
            "-of","json",str(destination)
        ]))["streams"]
        video_stream=next((x for x in streams if x.get("codec_type")=="video"),None)
        audio_stream=next((x for x in streams if x.get("codec_type")=="audio"),None)
        if video_stream and audio_stream:
            try:
                frame_tolerance=2*float(info["fps"].split("/")[1])/float(info["fps"].split("/")[0])
                video_start=float(video_stream.get("start_time",0))
                audio_start=float(audio_stream.get("start_time",0))
                video_duration=float(video_stream["duration"])
                audio_duration=float(audio_stream["duration"])
                if abs(video_start-audio_start)>frame_tolerance or abs(video_duration-audio_duration)>frame_tolerance:
                    raise RuntimeError("La sincronización entre audio y vídeo supera la tolerancia de dos fotogramas.")
            except (KeyError,ValueError,ZeroDivisionError):
                pass


class AutoShortApp:
    def __init__(self, root):
        self.root = root
        root.title("AutoShort")
        root.geometry("1000x660")
        root.minsize(850, 610)
        self.video = tk.StringVar()
        self.output = tk.StringVar()
        self.duration = tk.StringVar(value="60")
        self.resolution = tk.StringVar(value="720")
        self.output_format = tk.StringVar(value="vertical")
        self.cut_mode = tk.StringVar(value="dialogue")
        self.tolerance = tk.StringVar(value="15")
        self.highlights = tk.StringVar(value="10")
        self.fill_mode = tk.StringVar(value="crop")
        self.mirror = tk.BooleanVar(value=False)
        self.zoom = tk.BooleanVar(value=True)
        self.glitch = tk.BooleanVar(value=True)
        self.effect_flash = tk.BooleanVar(value=True)
        self.effect_hue = tk.BooleanVar(value=False)
        self.effect_vignette = tk.BooleanVar(value=True)
        self.effect_sharpen = tk.BooleanVar(value=True)
        self.effect_dvd_bounce = tk.BooleanVar(value=True)
        self.original_pitch = tk.BooleanVar(value=True)
        self.kinetic_lines = tk.BooleanVar(value=True)
        self.interval = tk.StringVar(value="1")
        self.quality = tk.StringVar(value="Muy rápido")
        self.denoise = tk.BooleanVar(value=False)
        self.deband = tk.BooleanVar(value=False)
        self.normalize_audio = tk.BooleanVar(value=False)
        self.visual = tk.StringVar(value="Cinematográfico")
        self.intensity = tk.StringVar(value="Alta")
        self.compare = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="Selecciona un vídeo.")
        self.detail = tk.StringVar()
        self.count = tk.StringVar(value="Total: —    Creados: 0    Pendientes: —")
        self.progress = tk.DoubleVar()
        self.events = queue.Queue()
        self.auto_export_after_plan = False
        self.resume_after_plan = False
        self.remove_silence = tk.BooleanVar(value=True)
        self.silence_min = tk.StringVar(value="1.0")
        self.silence_keep = tk.StringVar(value="0.25")
        self.silence_noise_db = tk.StringVar(value="-32")
        self.silence_margin = tk.StringVar(value="0.08")
        self.silence_review = tk.BooleanVar(value=False)
        self.sound_effects = tk.BooleanVar(value=True)
        self.ffmpeg = find_executable("ffmpeg")
        self.ffprobe = find_executable("ffprobe")
        self.cut_plan = []
        self.scenes = []
        self.info = None
        self.plan_key = None
        self.busy = False
        self.cancel_requested = threading.Event()
        self.pause_requested = threading.Event()
        self.current_process = None
        self.build_ui()
        for var in (self.video,self.duration,self.cut_mode,self.tolerance,self.highlights):
            var.trace_add("write", self.invalidate)
        if not self.ffmpeg or not self.ffprobe:
            self.status.set("No se encontró FFmpeg/FFprobe. Consulta LEEME.txt.")
        root.after(100, self.poll_events)

    def build_ui(self):
        style = ttk.Style()
        if "clam" in style.theme_names(): style.theme_use("clam")
        style.configure("TFrame", background="#f4f6f8")
        style.configure("TLabel", background="#f4f6f8", foreground="#172033", font=("Segoe UI",10))
        style.configure("Title.TLabel", font=("Segoe UI",23,"bold"))
        style.configure("Count.TLabel", font=("Segoe UI",13,"bold"))
        style.configure("Primary.TButton", font=("Segoe UI",11,"bold"), padding=(14,9))
        outer=ttk.Frame(self.root,padding=14); outer.pack(fill="both",expand=True)
        ttk.Label(outer,text="AutoShort",style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer,text="Convierte un vídeo en Shorts con un solo clic.").pack(anchor="w",pady=(0,10))
        for label,var,fn in (("Vídeo",self.video,self.choose_video),("Destino",self.output,self.choose_output)):
            row=ttk.Frame(outer); row.pack(fill="x",pady=3)
            ttk.Label(row,text=label,width=9).pack(side="left")
            ttk.Entry(row,textvariable=var).pack(side="left",fill="x",expand=True)
            ttk.Button(row,text="Examinar",command=fn).pack(side="left",padx=(6,0))
        quick=ttk.LabelFrame(outer,text="Configuración rápida",padding=10); quick.pack(fill="x",pady=9)
        ttk.Label(quick,text="Duración de cada Short").grid(row=0,column=0,sticky="w")
        ttk.Combobox(quick,textvariable=self.duration,values=("15","30","60","90"),state="readonly",width=8).grid(row=0,column=1,sticky="w",padx=8)
        ttk.Label(quick,text="Formato").grid(row=0,column=2,sticky="w",padx=(18,0))
        ttk.Combobox(quick,textvariable=self.output_format,values=("vertical","original"),state="readonly",width=12).grid(row=0,column=3,sticky="w",padx=8)
        ttk.Label(quick,text="Resolución vertical").grid(row=0,column=4,sticky="w",padx=(18,0))
        ttk.Combobox(quick,textvariable=self.resolution,values=("720","1080"),state="readonly",width=8).grid(row=0,column=5,sticky="w",padx=8)
        row=ttk.Frame(outer); row.pack(fill="x",pady=(2,8))
        self.generate_button=ttk.Button(row,text="GENERAR SHORTS",style="Primary.TButton",command=self.generate); self.generate_button.pack(side="left")
        self.resume_button=ttk.Button(row,text="REANUDAR EXPORTACIÓN",command=self.resume,state="disabled"); self.resume_button.pack(side="left",padx=6)
        self.pause_button=ttk.Button(row,text="Pausar",command=self.pause,state="disabled"); self.pause_button.pack(side="left",padx=6)
        self.cancel_button=ttk.Button(row,text="Cancelar",command=self.cancel,state="disabled"); self.cancel_button.pack(side="left")
        ttk.Button(row,text="Abrir salida",command=self.open_output).pack(side="right")
        ttk.Button(outer,text="Edición musical: Híbrido / Cool Edit / Conversacional",command=self.open_music_editor).pack(anchor="w",pady=(0,4))
        ttk.Label(outer,textvariable=self.count,style="Count.TLabel").pack(anchor="w",pady=(4,0))
        ttk.Progressbar(outer,variable=self.progress,maximum=100).pack(fill="x",pady=5)
        ttk.Label(outer,textvariable=self.status,wraplength=900).pack(anchor="w")
        ttk.Label(outer,textvariable=self.detail,foreground="#64748b",wraplength=900).pack(anchor="w")
        self.advanced_visible=False
        self.advanced_toggle=ttk.Button(outer,text="Mostrar opciones avanzadas",command=self.toggle_advanced); self.advanced_toggle.pack(anchor="w",pady=(10,3))
        self.advanced_frame=ttk.LabelFrame(outer,text="Opciones avanzadas",padding=8)
        controls=ttk.Frame(self.advanced_frame); controls.pack(fill="x")
        def combo(parent,row,label,var,values):
            ttk.Label(parent,text=label).grid(row=row,column=0,sticky="w",pady=3)
            ttk.Combobox(parent,textvariable=var,values=values,state="readonly",width=15).grid(row=row,column=1,sticky="w",padx=8)
        combo(controls,0,"Modo de corte",self.cut_mode,("dialogue","fixed","scene","adaptive","highlights"))
        combo(controls,1,"Tolerancia (s)",self.tolerance,("3","5","8","12","15"))
        combo(controls,2,"Máx. destacados",self.highlights,("3","5","10","20","30"))
        combo(controls,3,"Encuadre",self.fill_mode,("crop","fit","smart"))
        combo(controls,4,"Efecto cada (s)",self.interval,("1","2","3","4","5","10","15","20","30"))
        combo(controls,5,"Calidad",self.quality,tuple(QUALITY_PROFILES))
        for row,label,var in ((0,"Zoom suave",self.zoom),(1,"Glitch cromático",self.glitch),(2,"Flash de luz",self.effect_flash),(3,"Cambio de tono",self.effect_hue),(4,"Viñeta dinámica",self.effect_vignette),(5,"Enfoque pulsado",self.effect_sharpen),(6,"Espejo horizontal",self.mirror),(7,"Reducir ruido",self.denoise),(8,"Eliminar bandas",self.deband),(9,"Normalizar audio",self.normalize_audio)):
            ttk.Checkbutton(controls,text=label,variable=var).grid(row=row,column=2,sticky="w",padx=12)
        combo(controls,6,"Perfil visual",self.visual,VISUAL_PROFILES)
        combo(controls,7,"Intensidad",self.intensity,tuple(VISUAL_INTENSITIES))
        ttk.Checkbutton(controls,text="Logo flotante rebotador (cambia de color al chocar)",variable=self.effect_dvd_bounce).grid(row=10,column=2,sticky="w",padx=12)
        ttk.Checkbutton(controls,text="Graves/agudos del audio original",variable=self.original_pitch).grid(row=11,column=2,sticky="w",padx=12)
        ttk.Checkbutton(controls,text="Líneas y detalles cinéticos",variable=self.kinetic_lines).grid(row=12,column=2,sticky="w",padx=12)
        ttk.Checkbutton(controls,text="Vista previa antes/después",variable=self.compare).grid(row=8,column=0,columnspan=2,sticky="w")
        ttk.Checkbutton(controls,text="Eliminar silencios prolongados",variable=self.remove_silence).grid(row=9,column=0,columnspan=2,sticky="w",pady=(8,2))
        combo(controls,10,"Silencio mínimo (s)",self.silence_min,("0.6","0.8","1.0","1.5","2.0","3.0"))
        combo(controls,11,"Pausa que se conserva (s)",self.silence_keep,("0.10","0.25","0.40","0.60","0.80"))
        combo(controls,12,"Umbral acústico (dB)",self.silence_noise_db,("-40","-36","-32","-28","-24"))
        combo(controls,13,"Margen de seguridad (s)",self.silence_margin,("0.00","0.05","0.08","0.12","0.20"))
        ttk.Checkbutton(controls,text="Pedir revisión de cortes detectados antes de exportar",variable=self.silence_review).grid(row=14,column=0,columnspan=3,sticky="w")
        ttk.Checkbutton(controls,text="Efectos de sonido (cada 1 s)",variable=self.sound_effects).grid(row=15,column=0,columnspan=3,sticky="w",pady=(4,2))
        ttk.Label(controls,text="Detecta silencio acústico, no voz: música o ruido continuo pueden ocultar pausas.").grid(row=16,column=0,columnspan=3,sticky="w",pady=(2,0))
        review=ttk.LabelFrame(self.advanced_frame,text="Plan y revisión de Shorts",padding=6); review.pack(fill="both",expand=True,pady=(8,0))
        table_frame=ttk.Frame(review); table_frame.pack(fill="both",expand=True)
        self.tree=ttk.Treeview(table_frame,columns=("num","start","end","duration"),show="headings",height=5,selectmode="browse")
        for col,label,width in (("num","#",45),("start","Inicio",92),("end","Fin",92),("duration","Duración",85)):
            self.tree.heading(col,text=label); self.tree.column(col,width=width,anchor="center",stretch=True)
        scroll=ttk.Scrollbar(table_frame,orient="vertical",command=self.tree.yview); self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left",fill="both",expand=True); scroll.pack(side="right",fill="y")
        review_row=ttk.Frame(review); review_row.pack(fill="x",pady=(5,0)); self.review_buttons=[]
        for label,fn in (("Vista previa",self.preview),("Final −1 s",lambda:self.adjust(-1)),("Final +1 s",lambda:self.adjust(1))):
            b=ttk.Button(review_row,text=label,command=fn,state="disabled"); b.pack(side="left",padx=(0,5)); self.review_buttons.append(b)

    def open_music_editor(self):
        if self.busy:
            return
        from cool_edit_ui import open_editor
        open_editor(self)

    def toggle_advanced(self):
        if self.advanced_visible:
            self.advanced_frame.pack_forget(); self.advanced_toggle.configure(text="Mostrar opciones avanzadas")
        else:
            self.advanced_frame.pack(fill="both",expand=True,pady=(0,6)); self.advanced_toggle.configure(text="Ocultar opciones avanzadas")
        self.advanced_visible=not self.advanced_visible

    def generate(self):
        if self.busy: return
        if not self.video.get().strip(): self.choose_video()
        if not self.video.get().strip(): return
        if not self.output.get().strip(): self.output.set(str(Path(self.video.get().strip().strip(chr(34))).parent/"AutoShort_Output"))
        self.auto_export_after_plan=True
        self.resume_after_plan=False
        self.create_plan()
    def resume(self):
        """Rebuild the plan, then resume only if the saved session matches exactly."""
        if self.busy:
            return
        if not self.video.get().strip():
            self.choose_video()
        if not self.video.get().strip():
            return
        if not self.output.get().strip():
            self.output.set(str(Path(self.video.get().strip().strip(chr(34))).parent/"AutoShort_Output"))
        self.auto_export_after_plan=False
        self.resume_after_plan=True
        self.status.set("Comprobando la sesión guardada y reconstruyendo el plan para reanudar...")
        self.create_plan()

    def key(self):
        return tuple(v.get() for v in (self.video,self.duration,self.cut_mode,self.tolerance,self.highlights))

    def invalidate(self,*_):
        if not self.busy:
            self.cut_plan = []
            self.plan_key = None
            self.resume_after_plan = False
            self.refresh()
            self.update_controls(False)
            self.count.set("Total: —    Creados: 0    Pendientes: —")
            self.progress.set(0)
            self.status.set("Configuración modificada: analiza de nuevo.")

    def choose_video(self):
        value = filedialog.askopenfilename(filetypes=[("Vídeos","*.mp4 *.mkv *.mov *.avi *.webm *.m4v"),("Todos","*.*")])
        if value:
            self.video.set(value)
            if not self.output.get():
                self.output.set(str(Path(value).parent/"AutoShort_Output"))

    def choose_output(self):
        value = filedialog.askdirectory()
        if value:
            self.output.set(value)

    def settings(self):
        return Settings(self.output_format.get(),self.resolution.get(),self.mirror.get(),self.zoom.get(),
                        self.glitch.get(),int(self.interval.get()),self.fill_mode.get(),self.quality.get(),
                        self.denoise.get(),self.deband.get(),self.normalize_audio.get(),
                        self.visual.get(),self.intensity.get(),self.effect_flash.get(),
                        self.effect_hue.get(),self.effect_vignette.get(),self.effect_sharpen.get(),
                        remove_silence=self.remove_silence.get(),
                        silence_min=float(self.silence_min.get()),
                        silence_keep=float(self.silence_keep.get()),
                        silence_noise_db=float(self.silence_noise_db.get()),
                        silence_margin=float(self.silence_margin.get()),
                        silence_review=self.silence_review.get(),
                        sound_effects=self.sound_effects.get(),
                        effect_dvd_bounce=self.effect_dvd_bounce.get(),
                        original_pitch=self.original_pitch.get(),kinetic_lines=self.kinetic_lines.get())

    def update_controls(self,busy,exporting=False):
        self.busy = busy
        valid = bool(self.cut_plan) and self.plan_key == self.key()
        self.generate_button.configure(state="disabled" if busy else "normal")
        self.resume_button.configure(state="normal" if not busy and bool(self.video.get().strip()) else "disabled")
        for b in self.review_buttons:
            b.configure(state="normal" if not busy and valid else "disabled")
        self.pause_button.configure(state="normal" if exporting else "disabled")
        self.cancel_button.configure(state="normal" if exporting else "disabled")

    def create_plan(self):
        if self.busy:
            return
        video = Path(self.video.get().strip().strip('"'))
        if not video.is_file() or not self.ffmpeg or not self.ffprobe:
            messagebox.showerror("AutoShort","Selecciona un vídeo válido y comprueba FFmpeg/FFprobe.")
            return
        key = self.key()
        mode,target,tolerance,limit = self.cut_mode.get(),int(self.duration.get()),int(self.tolerance.get()),int(self.highlights.get())
        self.cut_plan = []
        self.plan_key = None
        self.refresh()
        self.update_controls(True)
        self.count.set("Total: —    Creados: 0    Pendientes: —")
        self.progress.set(0)
        self.status.set("Analizando vídeo; todavía no se está exportando.")
        def work():
            try:
                info = probe_media(self.ffprobe,video)
                scenes,levels = [],{}
                if mode == "dialogue":
                    self.events.put(("status","Analizando pausas de audio para proteger los diálogos..."))
                    pauses = detect_audio_pauses(self.ffmpeg,video,info["duration"]) if info["audio"] else []
                    plan = build_dialogue_cut_plan(info["duration"],target,pauses,tolerance)
                    if len(plan)==1 and info["duration"]>target+tolerance:
                        self.events.put(("status","No se detectaron pausas acústicas seguras. Se conservará el diálogo completo en un único segmento."))
                else:
                    if mode == "adaptive":
                        scenes = adaptive_scenes(video)
                    elif mode in ("scene","highlights"):
                        scenes,levels = analyze_signals(self.ffmpeg,video,info,mode=="highlights")
                    if mode=="highlights":
                        plan = build_highlights(info["duration"],target,scenes,levels,limit)
                    else:
                        plan = build_cut_plan(info["duration"],target,mode,scenes,tolerance)
                self.events.put(("plan",key,video,info,scenes,plan))
            except Exception as exc:
                self.events.put(("error",str(exc)))
        threading.Thread(target=work,daemon=True).start()

    @staticmethod
    def fmt(t):
        minutes,seconds = divmod(t,60)
        hours,minutes = divmod(int(minutes),60)
        return f"{hours:02d}:{minutes:02d}:{seconds:04.1f}"

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for i,(a,b) in enumerate(self.cut_plan):
            self.tree.insert("","end",iid=str(i),values=(i+1,self.fmt(a),self.fmt(b),f"{b-a:.1f} s"))

    def selected(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("AutoShort","Selecciona un Short de la lista.")
            return None
        return int(selection[0])

    def adjust(self,delta):
        if self.busy or self.plan_key != self.key():
            return
        i = self.selected()
        if i is None:
            return
        a,b = self.cut_plan[i]
        new = b+delta
        contiguous = self.cut_mode.get()!="highlights"
        if contiguous and i==len(self.cut_plan)-1:
            return
        next_end = self.cut_plan[i+1][1] if contiguous else self.cut_plan[i+1][0] if i+1<len(self.cut_plan) else self.info["duration"]
        if new<a+2 or new>next_end-(2 if contiguous else 0):
            return
        self.cut_plan[i]=(a,new)
        if contiguous:
            self.cut_plan[i+1]=(new,next_end)
        self.refresh()
        self.tree.selection_set(str(i))

    def preview(self):
        i = self.selected()
        if i is None or self.busy or self.plan_key != self.key():
            return
        a,b = self.cut_plan[i]
        settings = self.settings()
        video,info,scenes = self.plan_video,self.info,list(self.scenes)
        self.update_controls(True)
        compare = self.compare.get()
        self.status.set("Preparando vista previa de hasta 8 segundos.")
        def work():
            try:
                end = min(b,a+8)
                preview_dir = Path(tempfile.gettempdir())/"AutoShort_Previews"
                preview_dir.mkdir(exist_ok=True)
                dest = preview_dir/f"preview_{os.getpid()}_{i+1}.mp4"
                anchors = smart_anchors(video,a,end,scenes) if settings.fill_mode=="smart" and settings.output_format=="vertical" else None
                metrics = analyze_visual(self.ffmpeg,video,info,a,b) if settings.visual=="Adaptativo" else None
                audio_pauses = []
                if info["audio"] and settings.remove_silence:
                    self.events.put(("status","Detectando silencios largos para la vista previa..."))
                    all_pauses = detect_audio_pauses(self.ffmpeg,video,info["duration"],noise_db=settings.silence_noise_db,min_silence=settings.silence_min)
                    audio_pauses = [(max(0.0,x-a),min(end-a,y-a)) for x,y in all_pauses if y>a and x<end]
                cmd = render_command(self.ffmpeg,video,info,a,end,settings,scenes,dest,anchors,metrics,compare,
                                     audio_pauses if info["audio"] and settings.remove_silence and not compare else None)
                run_capture(cmd)
                self.events.put(("preview",str(dest),compare))
            except Exception as exc:
                self.events.put(("error",str(exc)))
        threading.Thread(target=work,daemon=True).start()

    def export(self,resume_only=False):
        if self.busy or not self.cut_plan or self.plan_key != self.key():
            return
        settings = self.settings()
        try:
            if settings.fill_mode=="smart" and settings.output_format=="vertical":
                import cv2
            output = Path(self.output.get().strip() or self.plan_video.parent/"AutoShort_Output")
            output.mkdir(parents=True,exist_ok=True)
            self.output.set(str(output))
            if resume_only and not matching_export_session(self.plan_video,output,self.cut_plan,settings):
                self.resume_after_plan=False
                messagebox.showwarning(
                    "No hay una sesión compatible",
                    "No se encontró una sesión anterior con el mismo vídeo, plan y configuración.\\n\\n"
                    "No se sobrescribió ningún Short. Usa GENERAR SHORTS para iniciar una exportación nueva."
                )
                self.status.set("No existe una sesión compatible para reanudar.")
                self.update_controls(False)
                return
        except ImportError:
            messagebox.showerror("AutoShort","Para encuadre smart instala: py -m pip install opencv-python")
            return
        except Exception as exc:
            messagebox.showerror("AutoShort",str(exc))
            return
        self.cancel_requested.clear()
        self.pause_requested.clear()
        self.update_controls(True,True)
        self.progress.set(0)
        self.set_count(0,len(self.cut_plan))
        self.status.set("Reanudando: se verificarán y conservarán los Shorts ya terminados." if resume_only else "Preparando exportación; se omitirán Shorts ya terminados y verificados.")
        self.resume_after_plan=False
        threading.Thread(target=self.export_worker,args=(self.plan_video,output,list(self.cut_plan),self.info,list(self.scenes),settings),daemon=True).start()
        return
        # La exportación se ejecuta en segundo plano.
    def execute_export(self,command,on_progress=None):
        if self.cancel_requested.is_set():
            raise InterruptedError
        with tempfile.TemporaryFile(mode="w+t",encoding="utf-8") as err:
            with subprocess.Popen(command,stdout=subprocess.PIPE,stderr=err,text=True,
                                  encoding="utf-8",errors="replace",creationflags=FLAGS) as proc:
                self.current_process = proc
                try:
                    if self.cancel_requested.is_set():
                        proc.terminate()
                    for line in proc.stdout:
                        if on_progress and line.startswith("out_time_us="):
                            try:
                                on_progress(int(line.split("=",1)[1])/1e6)
                            except ValueError:
                                pass
                    result = proc.wait()
                finally:
                    self.current_process = None
                if self.cancel_requested.is_set():
                    raise InterruptedError
                if result:
                    err.seek(0)
                    raise RuntimeError(err.read()[-3000:] or "Falló un proceso de exportación.")

    def remove_partial_safely(self,path):
        """Remove an export temp file without masking the real export error on Windows."""
        try:
            path.unlink(missing_ok=True)
            return True
        except PermissionError:
            return False
        except OSError:
            return False

    def export_worker(self,video,output,plan,info,scenes,settings):
        partial_files = []
        try:
            manifest = export_manifest_path(video,output)
            session = export_session_data(video,plan,settings)
            completed_files = {}
            try:
                previous = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(previous, dict) and previous.get("session") == session:
                    records = previous.get("completed", {})
                    if isinstance(records, dict):
                        completed_files = {key: value for key, value in records.items()
                                           if isinstance(value, str)}
            except (OSError, ValueError, TypeError):
                pass

            def save_progress():
                temporary = manifest.with_suffix(".tmp")
                temporary.write_text(json.dumps({"session": session, "completed": completed_files},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, manifest)

            save_progress()
            if settings.fill_mode=="smart" and settings.output_format=="vertical" and not scenes:
                self.events.put(("status","Detectando escenas para el encuadre inteligente..."))
                scenes,_=analyze_signals(self.ffmpeg,video,info)
            all_pauses=[]
            if info["audio"] and settings.remove_silence:
                self.events.put(("status","Detectando silencios largos para conservar 0,25 s de pausa..."))
                all_pauses=detect_audio_pauses(self.ffmpeg,video,info["duration"],noise_db=settings.silence_noise_db,min_silence=settings.silence_min)
                if settings.silence_review and all_pauses:
                    approved=threading.Event()
                    decision={"approved":False}
                    self.events.put(("silence_review",all_pauses,approved,decision))
                    while not approved.wait(0.2):
                        if self.cancel_requested.is_set():
                            raise InterruptedError
                    if not decision["approved"]:
                        self.events.put(("cancelled",))
                        return
            completed = 0
            total = len(plan)
            for index,(a,b) in enumerate(plan):
                if self.cancel_requested.is_set():
                    raise InterruptedError
                if self.pause_requested.is_set():
                    self.events.put(("paused",))
                    return
                destination = output/f"{safe_stem(video)}_short_{index+1:03d}.mp4"
                clip_pauses=[(max(0.0,x-a),min(b-a,y-a)) for x,y in all_pauses if y>a and x<b]
                keep_intervals=build_keep_intervals(b-a,clip_pauses,settings.silence_min,settings.silence_keep,settings.silence_margin) if info["audio"] and settings.remove_silence else [(0.0,b-a)]
                keep_intervals=align_intervals_to_frames(keep_intervals,info.get('fps','30'))
                expected_duration=kept_duration(keep_intervals)
                recorded = completed_files.get(str(index+1))
                if recorded and Path(recorded).name == recorded and (output/recorded).is_file():
                    try:
                        verify_output(self.ffprobe,output/recorded,info,settings,expected_duration / 1.20)
                        completed += 1
                        self.events.put(("progress",completed,total,recorded))
                        continue
                    except Exception:
                        completed_files.pop(str(index+1), None)
                        save_progress()
                self.events.put(("status",f"Preparando Short {index+1} de {total}"))
                anchors = smart_anchors(video,a,b,scenes) if settings.fill_mode=="smart" and settings.output_format=="vertical" else None
                temp = output/(destination.stem + ".partial.mp4")
                partial_files.append(temp)
                if not self.remove_partial_safely(temp):
                    raise RuntimeError(
                        f"No se puede reutilizar el temporal {temp.name}: Windows lo mantiene abierto. "
                        "Cierra el reproductor de vídeo y desactiva el panel de vista previa del Explorador."
                    )
                metrics = None
                if settings.visual == "Adaptativo":
                    self.events.put(("status",f"Analizando calidad visual: Short {index+1} de {total}"))
                    metrics = analyze_visual(self.ffmpeg,video,info,a,b,self.cancel_requested.is_set)
                cmd=render_command(self.ffmpeg,video,info,a,b,settings,scenes,temp,anchors,metrics,audio_pauses=clip_pauses if info["audio"] and settings.remove_silence else None)
                self.events.put(("status",f"Exportando Short {index+1} de {total}"))
                self.execute_export(cmd,lambda t:self.events.put(("rendering",100*(completed+max(0,min(t/(b-a),.99)))/total)))
                verify_output(self.ffprobe,temp,info,settings,expected_duration / 1.20)
                if self.cancel_requested.is_set():
                    raise InterruptedError
                try:
                    os.replace(temp,destination)
                except PermissionError:
                    # Windows puede bloquear el MP4 de destino si está abierto en un reproductor.
                    # No se borra ni se sobrescribe ese archivo: publicamos el nuevo con otro nombre.
                    stem, suffix = destination.stem, destination.suffix
                    version = 2
                    while True:
                        alternate = destination.with_name(f"{stem}_nuevo_{version:02d}{suffix}")
                        if not alternate.exists():
                            try:
                                os.replace(temp,alternate)
                                destination = alternate
                                self.events.put(("status",f"El archivo anterior estaba en uso; guardado como {destination.name}"))
                                break
                            except FileExistsError:
                                version += 1
                                continue
                        version += 1
                partial_files.remove(temp)
                completed_files[str(index+1)] = destination.name
                save_progress()
                completed += 1
                self.events.put(("progress",completed,total,destination.name))
                if self.pause_requested.is_set():
                    self.events.put(("paused",))
                    return
            self.events.put(("done",str(output),total))
        except InterruptedError:
            locked=[]
            for path in partial_files:
                if not self.remove_partial_safely(path):
                    locked.append(path.name)
            if locked:
                self.events.put(("status","Cancelado. Algunos temporales siguen abiertos y no se pudieron borrar: "+", ".join(locked)))
            self.events.put(("cancelled",))
        except Exception as exc:
            # Cleanup must never replace the original export exception with WinError 32.
            locked=[]
            for path in partial_files:
                if not self.remove_partial_safely(path):
                    locked.append(path.name)
            message=str(exc)
            if locked:
                message += "\nWindows mantiene abiertos estos temporales; ciérralos manualmente cuando termine el proceso: "+", ".join(locked)
            self.events.put(("error",message))

    def set_count(self,created,total):
        self.count.set(f"Total: {total}    Creados: {created}    Pendientes: {total-created}")

    def pause(self):
        self.pause_requested.set()
        self.status.set("Pausa solicitada; se terminará el Short actual y se conservará el progreso.")

    def cancel(self):
        self.cancel_requested.set()
        self.pause_requested.clear()
        process=self.current_process
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self.status.set("Cancelando; los archivos verificados se conservarán.")

    def poll_events(self):
        try:
            while True:
                event=self.events.get_nowait()
                kind=event[0]
                if kind=="plan":
                    _,key,video,info,scenes,plan=event
                    if key==self.key():
                        self.plan_key,self.plan_video,self.info,self.scenes,self.cut_plan=key,video,info,scenes,plan
                        self.refresh()
                        self.set_count(0,len(plan))
                        self.status.set(f"Plan listo: {len(plan)} Shorts; iniciando exportación automática.")
                        self.detail.set("Cortes fijos y efectos predeterminados activados.")
                        if self.resume_after_plan:
                            self.root.after(150,lambda:self.export(resume_only=True))
                        elif self.auto_export_after_plan:
                            self.auto_export_after_plan=False
                            self.root.after(150,self.export)
                    else:
                        self.status.set("Configuración modificada; analiza de nuevo.")
                    self.update_controls(False)
                elif kind=="preview":
                    self.update_controls(False)
                    self.status.set("Vista previa lista: antes a la izquierda, después a la derecha." if event[2] else "Vista previa lista.")
                    try:
                        os.startfile(event[1])
                    except (AttributeError,OSError):
                        self.detail.set(event[1])
                elif kind=="silence_review":
                    pauses,approved,decision=event[1],event[2],event[3]
                    preview="\\n".join("{:.2f}s - {:.2f}s ({:.2f}s)".format(a,b,b-a) for a,b in pauses[:25])
                    extra="\\n... y {} intervalos más.".format(len(pauses)-25) if len(pauses)>25 else ""
                    answer=messagebox.askyesno(
                        "Revisar silencios",
                        "Se detectaron {} intervalos acústicos.\\n\\n{}{}\\n\\n¿Aplicar estos cortes?".format(len(pauses),preview,extra)
                    )
                    decision["approved"]=answer
                    approved.set()
                elif kind=="status":
                    self.status.set(event[1])
                elif kind=="rendering":
                    self.progress.set(event[1])
                elif kind=="progress":
                    _,n,total,name=event
                    self.set_count(n,total)
                    self.progress.set(n/total*100)
                    self.detail.set(name)
                elif kind=="done":
                    self.progress.set(100)
                    self.set_count(event[2],event[2])
                    self.status.set(f"Completado: {event[2]} Shorts verificados.")
                    self.detail.set(event[1])
                    self.update_controls(False)
                elif kind=="paused":
                    self.status.set("Exportación pausada. Pulsa Exportar Shorts para continuar con los pendientes.")
                    self.update_controls(False)
                elif kind=="cancelled":
                    self.status.set("Exportación cancelada; se conservaron los Shorts completados.")
                    self.update_controls(False)
                elif kind=="error":
                    self.auto_export_after_plan=False
                    self.resume_after_plan=False
                    self.status.set("No se pudo completar la operación.")
                    self.detail.set(event[1][-500:])
                    self.update_controls(False)
                    messagebox.showerror("AutoShort",event[1])
        except queue.Empty:
            pass
        self.root.after(100,self.poll_events)

    def open_output(self):
        if self.output.get() and Path(self.output.get()).is_dir():
            os.startfile(self.output.get())
        else:
            messagebox.showinfo("AutoShort","La carpeta de salida todavía no existe.")


def main():
    root=tk.Tk()
    AutoShortApp(root)
    root.mainloop()


if __name__=="__main__":
    main()


