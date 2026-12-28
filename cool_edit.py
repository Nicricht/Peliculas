"""Local, beat-driven edits. Analysis uses small PCM/video proxies, render uses FFmpeg."""
from dataclasses import dataclass, asdict, replace
from pathlib import Path
import json
import math
import os
import re
import subprocess
import tempfile
import threading

import main as core

PROFILES = {
    "Suave": (1.7, 0.07, 0.14),
    "Equilibrada": (0.72, 0.20, 0.42),
    "Intensa": (0.38, 0.30, 0.62),
}
SR, HOP, WINDOW = 22050, 220, 1024
MAX_DURATION = 60
MAX_SCAN = 180


@dataclass(frozen=True)
class Event:
    time: float
    strength: float
    kind: str
    beat: bool = False
    energy: float = 0.0


@dataclass(frozen=True)
class Rhythm:
    bpm: float
    events: tuple
    tempo_changes: tuple
    transitions: tuple = ()


@dataclass(frozen=True)
class Shot:
    start_frame: int
    end_frame: int
    source_start: float
    source_length: float
    effect: str
    event_time: float | None
    ramp: float
    repeat: bool = False


@dataclass(frozen=True)
class Options:
    duration: float = 15
    fps: int = 30
    resolution: str = "1080"
    intensity: str = "Intensa"
    video_start: float = 0
    music_start: float = 0
    license_note: str = ""
    title: str = ""
    music_volume: float = 0.18
    mode: str = "Cool Edit"
    subtitles: str = ""
    quality: str = "Rápido"

    def validate(self):
        if not all(math.isfinite(v) for v in (self.duration, self.video_start, self.music_start, self.music_volume)):
            raise ValueError("Los valores numéricos deben ser finitos.")
        if not 3 <= self.duration <= MAX_DURATION or self.fps not in (30, 60):
            raise ValueError("Duración 3–60 segundos; FPS 30 o 60.")
        if self.resolution not in ("720", "1080") or self.intensity not in PROFILES:
            raise ValueError("Resolución o intensidad no válida.")
        if min(self.video_start, self.music_start) < 0 or not 0 <= self.music_volume <= 0.5:
            raise ValueError("Inicio o volumen de música no válido.")
        if self.mode not in ("Cool Edit", "Conversacional", "Híbrido") or self.quality not in core.QUALITY_PROFILES:
            raise ValueError("Modo o calidad no válidos.")
        if self.mode == "Cool Edit" and self.subtitles:
            raise ValueError("El SRT corresponde al modo conversacional o híbrido; usa Título en Cool Edit.")
        if not self.license_note.strip():
            raise ValueError("Registra el permiso o licencia de la pista musical.")


class Runner:
    """Cancelable subprocesses, no shell, no network."""
    def __init__(self, cancel=None):
        self.cancel = cancel or threading.Event()

    def check(self):
        if self.cancel.is_set():
            raise InterruptedError("Edición cancelada.")

    def __call__(self, args, cwd=None):
        self.check()
        with subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=core.FLAGS) as p:
            try:
                while True:
                    try:
                        stdout, stderr = p.communicate(timeout=.2)
                        break
                    except subprocess.TimeoutExpired:
                        self.check()
            except InterruptedError:
                p.kill()
                p.communicate()
                raise
        if p.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace")[-2500:])
        self.check()
        return stdout


def numpy():
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("Cool Edit necesita NumPy. Instala con: py -m pip install numpy") from exc
    return np


def probe(ffprobe, path, run):
    data = json.loads(run([ffprobe, "-v", "error", "-show_streams", "-show_format",
                           "-of", "json", str(path)]))
    if not math.isfinite(float(data["format"]["duration"])):
        raise ValueError("Duración no válida.")
    return data


def analyze_pcm(samples, sr=SR):
    """Spectral flux by band, onset peaks, pulse autocorrelation and energy changes.
    Kick/snare/drop are acoustic heuristics, not instrument separation."""
    np = numpy()
    samples = np.asarray(samples, dtype=np.float32)
    if len(samples) < WINDOW or np.max(np.abs(samples)) < 1e-5:
        return Rhythm(0., (), ())
    padded = np.pad(samples, (WINDOW//2, WINDOW//2))
    frames = np.lib.stride_tricks.sliding_window_view(padded, WINDOW)[::HOP]
    # Batch FFTs bound working memory for 60-second tracks.
    freqs = np.fft.rfftfreq(WINDOW, 1/sr)
    bands = [(35, 180), (180, 2500), (2500, 9000)]
    masks = [(freqs >= a) & (freqs < b) for a,b in bands]
    win = np.hanning(WINDOW).astype(np.float32)
    flux, rms, band_energy = [], [], []
    previous = None
    for i in range(0, len(frames), 256):
        block = frames[i:i+256]
        mag = np.abs(np.fft.rfft(block*win, axis=1))
        transformed = np.log1p(mag)
        delta = np.maximum(0, np.diff(transformed, axis=0, prepend=(
            previous if previous is not None else np.zeros_like(transformed[:1]))))
        previous = transformed[-1:]
        flux.extend(np.column_stack([delta[:, mask].mean(axis=1) for mask in masks]))
        band_energy.extend(np.column_stack([np.sqrt((mag[:, mask]**2).sum(axis=1)) for mask in masks]))
        rms.extend(np.sqrt(np.mean(block**2, axis=1)))
    flux, rms, band_energy = np.asarray(flux), np.asarray(rms), np.asarray(band_energy)
    scale = np.maximum(np.percentile(flux, 95, axis=0), .025)
    norm = flux/scale
    novelty = norm @ np.array([.49, .30, .21])
    # A dynamic local median guards against continuous loud/distorted music.
    radius = max(1, round(.3*sr/HOP))
    min_gap = max(1, round(.105*sr/HOP))
    candidates = []
    threshold_floor=max(.22,float(np.percentile(novelty,82))*.36,float(novelty.max())*.10)
    for i in range(1, len(novelty)-1):
        neighbourhood = novelty[max(0,i-radius):i+radius+1]
        threshold = max(threshold_floor, float(np.median(neighbourhood))*1.8)
        if novelty[i] >= threshold and novelty[i] >= novelty[i-1] and novelty[i] > novelty[i+1]:
            if candidates and i-candidates[-1] < min_gap:
                if novelty[i] > novelty[candidates[-1]]:
                    candidates[-1] = i
            else:
                candidates.append(i)
    if not candidates:
        return Rhythm(0., (), ())
    # Tempo is estimated from repeated onsets; the cuts use actual peaks.
    centered = novelty - novelty.mean()
    lo, hi = round(60/190*sr/HOP), min(len(centered)-1, round(60/65*sr/HOP))
    correlation = [float(np.dot(centered[:-k],centered[k:])) for k in range(lo,hi+1)]
    lag = lo + int(np.argmax(correlation)) if correlation else lo
    bpm = round(60*sr/(lag*HOP), 1) if len(candidates) >= 3 and correlation and max(correlation) > .08*max(float(np.dot(centered,centered)),1e-9) else 0.
    # Prefer the pulse phase with greatest low-band support, label nearby peaks.
    period = 60/bpm if bpm else 0
    times = np.asarray(candidates)*HOP/sr
    phase = 0.
    if period:
        phase = max(times[:min(24,len(times))], key=lambda t:
                    float(sum(novelty[i] * (1+min(norm[i,0],2)) *
                              max(0,1-abs((tm-t+period/2)%period-period/2)/.075)
                              for i,tm in zip(candidates,times))))
    max_strength = max(float(novelty[i]) for i in candidates)
    energy_scale = max(float(np.percentile(rms,95)), 1e-6)
    span = max(1, round(1.0*sr/HOP))
    events = []
    transitions = []
    last_transition = -10.
    last_drop = -10.
    for i,t in zip(candidates,times):
        bass, mid, high = norm[i]
        kind = "kick" if bass >= max(mid,high)*.85 else "snare" if mid+high >= bass*1.4 else "hit"
        pre = float(np.mean(rms[max(0,i-span):i])) if i else 0.
        post = float(np.mean(rms[i:i+span]))
        energy = min(1., float(np.max(rms[i:i+max(1,round(.12*sr/HOP))]))/energy_scale)
        if t > 1.0 and i+span<len(rms) and t-last_drop > 2 and post > max(pre*1.8, pre+.06*energy_scale) and energy > .55:
            kind, last_drop = "drop", float(t)
        if t>1 and i+span<len(rms) and t-last_transition>1.5 and abs(post-pre)>.07*energy_scale:
            if post>1.5*max(pre,1e-6) or pre>1.5*max(post,1e-6):
                transitions.append((round(float(t),4),"subida" if post>pre else "bajada"))
                last_transition=float(t)
        beat = bool(period and abs((t-phase+period/2)%period-period/2) <= .075)
        events.append(Event(round(float(t),4), min(1.,float(novelty[i])/max_strength),kind,beat,round(energy,3)))
    # Rolling autocorrelation estimates local tempo from the whole onset envelope,
    # not individual kick gaps (syncopation is not a real tempo change).
    changes = []
    section=max(1,round(4*sr/HOP))
    stride=max(1,round(2*sr/HOP))
    estimates=[]
    for i in range(0,max(0,len(novelty)-section+1),stride):
        local=novelty[i:i+section]-novelty[i:i+section].mean()
        power=float(np.dot(local,local))
        scores=[float(np.dot(local[:-k],local[k:])) for k in range(lo,hi+1)]
        if scores and max(scores)>.12*max(power,1e-9):
            lag_local=lo+int(np.argmax(scores))
            estimate=round(60*sr/(lag_local*HOP),1)
            estimates.append((round((i+section/2)*HOP/sr,3),estimate))
    for (t,v),(_,next_v) in zip(estimates,estimates[1:]):
        # Require a sustained change across overlapping windows.
        if abs(v-next_v)<=5 and (not changes or abs(v-changes[-1][1])>=8):
            changes.append((t,round((v+next_v)/2,1)))
    return Rhythm(bpm,tuple(events),tuple(changes),tuple(transitions))


def analyze_music(ffmpeg, path, start, duration, run):
    raw = run([ffmpeg,"-v","error","-ss",str(start),"-i",str(path),"-t",str(duration),
               "-map","0:a:0","-vn","-ac","1","-ar",str(SR),"-f","f32le","-"])
    return analyze_pcm(numpy().frombuffer(raw,dtype="<f4"))


def scan_video(ffmpeg, video, info, start, duration, run):
    """4-fps 96x54 grayscale proxy: visual changes and motion, not semantic relevance."""
    np = numpy()
    raw = run([ffmpeg,"-v","error","-ss",str(start),"-i",str(video),"-t",str(duration),
               "-map",f"0:{info['video_index']}","-an","-vf","fps=4,scale=96:54,format=gray",
               "-f","rawvideo","-pix_fmt","gray","-threads","1","-"])
    frames = np.frombuffer(raw,dtype=np.uint8).reshape(-1,54,96).astype(np.int16)
    diff = np.abs(np.diff(frames,axis=0)).mean(axis=(1,2))/255 if len(frames)>1 else []
    return [(start+(i+1)/4,float(v)) for i,v in enumerate(diff)]


def plan_shots(rhythm, duration, fps, source_start, source_duration, motion, intensity):
    min_secs, _, ramp = PROFILES[intensity]
    total = round(duration*fps)
    end_time = total/fps
    if not rhythm.events:
        raise ValueError("No se detectaron golpes rítmicos. Elige una pista con percusión clara.")
    # Actual musical onsets only; quantize to nearest output frame.
    boundaries = [(0,None)]
    transitions=dict(rhythm.transitions)
    for e in rhythm.events:
        frame = round(e.time*fps)
        if frame < 1 or frame >= total-max(1,round(min_secs*.55*fps)):
            continue
        gap = (frame-boundaries[-1][0])/fps
        strong = e.kind=="drop" or e.beat or e.kind=="kick" or e.strength>=.65 or e.time in transitions
        if strong and gap >= min_secs*(.72 if e.kind=="drop" else 1):
            boundaries.append((frame,e))
        elif e.kind=="drop" and len(boundaries)>1 and boundaries[-1][1].kind!="drop":
            # Replace a nearby ordinary cut rather than burying the drop inside a shot.
            if (frame-boundaries[-2][0])/fps >= min_secs*.72:
                boundaries[-1]=(frame,e)
    boundaries.append((total,None))
    # No invented rhythmic markers if the track has sparse onsets.
    shots = []
    last_flash = -20.
    for i, ((a,event),(b,_)) in enumerate(zip(boundaries,boundaries[1:])):
        dur=(b-a)/fps
        slot_a=source_start+source_duration*a/total
        slot_b=source_start+source_duration*b/total
        source_len=min(slot_b-slot_a, dur*(1.03 if intensity!="Suave" else 1.0))
        options=[(slot_a,0.)] + [(t,v) for t,v in motion if slot_a<=t<=slot_b-source_len]
        source_pos=max(options,key=lambda q:q[1])[0]
        effect="clean"
        if event:
            if event.kind=="drop" and a/fps-last_flash>=2:
                effect="drop"; last_flash=a/fps
            elif transitions.get(event.time)=="bajada" and intensity!="Suave":
                effect="wipe"
            elif event.kind=="snare" and intensity!="Suave" and i%3==0:
                effect="glitch"
            elif i%4==0 and intensity!="Suave":
                effect="wipe"
            elif event.kind=="kick" or event.beat:
                effect="zoom"
            else: effect="soft"
        repeat = bool(effect=="zoom" and intensity=="Intensa" and i%5==0 and i>0 and dur<=1.2)
        if repeat:
            prev=shots[-1]
            source_pos=prev.source_start
            source_len=min(source_len,prev.source_length)
        shots.append(Shot(a,b,source_pos,source_len,effect,event.time if event else None,
                          ramp if event and intensity!="Suave" else 0.,repeat))
    return shots


def font_file():
    choices=[Path(os.environ.get("WINDIR","C:/Windows"))/"Fonts"/"arial.ttf",
             Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    path=next((p for p in choices if p.is_file()),None)
    if path is None:
        raise RuntimeError("No se encontró una fuente para el título.")
    return str(path).replace("\\","/").replace(":",r"\:")


def shot_command(ffmpeg, video, info, shot, opt, dest, title=False):
    fps=opt.fps
    w,h=core.dimensions(info,"vertical",opt.resolution)
    count=shot.end_frame-shot.start_frame
    dur=count/fps
    _,zoom,_=PROFILES[opt.intensity]
    # Continuous time mapping with a positive derivative: slow, accelerate, slow.
    x=f"(T/{shot.source_length:.9f})"
    curve=f"({x}+{shot.ramp:.4f}*sin(2*PI*{x})/(2*PI))"
    filters=["setpts=PTS-STARTPTS",
             f"setpts='{dur:.9f}*{curve}/TB'",
             f"fps={fps}",
             f"tpad=stop_mode=clone:stop_duration={dur:.9f}",
             f"trim=end_frame={count}",
             f"scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2:flags=bicubic",
             f"crop={w}:{h}","setsar=1","format=yuv420p"]
    # Reuse the established restrained grading (no HDR conversion implied).
    _, finishing=core.visual_filters("Cinematográfico","Moderada",
                                      hdr=info.get("color_transfer") in ("smpte2084","arib-std-b67"))
    filters.extend(finishing)
    if shot.effect in ("drop","zoom","glitch"):
        amount=zoom*(2.0 if shot.effect=="drop" else 1.15)
        shake=shot.effect=="drop" and opt.intensity!="Suave"
        z=f"1+{amount:.3f}*exp(-on/{fps*.16:.3f})"
        sx=f"+min(iw*0.028,iw/2-iw/zoom/2)*sin(on*2.2)*exp(-on/{fps*.12:.3f})" if shake else ""
        sy=f"+min(ih*0.018,ih/2-ih/zoom/2)*cos(on*2.7)*exp(-on/{fps*.12:.3f})" if shake else ""
        filters.append(f"zoompan=z='{z}':x='iw/2-iw/zoom/2{sx}':y='ih/2-ih/zoom/2{sy}':d=1:s={w}x{h}:fps={fps}")
    if shot.effect=="drop":
        filters += ["eq=brightness=0.22:contrast=1.18:enable='lt(t,0.075)'",
                    "tmix=frames=5:weights='1 2 3 2 1':enable='lt(t,0.15)'"]
    elif shot.effect=="glitch":
        filters.append("rgbashift=rh=9:bh=-9:enable='lt(t,0.12)'")
    elif shot.effect=="soft":
        filters.append("eq=contrast=1.025:saturation=1.035")
    if title:
        filters.append(f"drawtext=fontfile='{font_file()}':textfile=title.txt:expansion=none:"
                       f"fontsize={round(w*.06)}:fontcolor=white:borderw=2:bordercolor=black:"
                       "x=(w-tw)/2:y=h*.73:enable='lt(t,1.1)'")
    vf=",".join(filters)
    cmd=[ffmpeg,"-v","error","-y","-ss",f"{shot.source_start:.9f}","-i",str(video),
         "-t",f"{dur:.9f}","-filter_complex_threads","1"]
    if shot.effect=="wipe":
        # A black panel slides out over the new shot, no timeline overlap.
        graph=f"[0:{info['video_index']}]{vf}[v];color=black:s={w}x{h}:r={fps}:d={dur:.6f}[mask];[v][mask]overlay=x='-w*min(1,t/0.16)':y=0:shortest=1[out]"
    else:
        graph=f"[0:{info['video_index']}]{vf}[out]"
    # Bound decoding to the selected source interval (input option, not output duration).
    cmd[cmd.index("-i"):cmd.index("-i")]=["-t",f"{shot.source_length:.9f}"]
    preset,crf=core.QUALITY_PROFILES[opt.quality]
    return cmd+["-filter_complex",graph,"-map","[out]","-an","-frames:v",str(count),
                "-c:v","libx264","-preset",preset,"-crf",str(crf),"-threads","3",
                "-pix_fmt","yuv420p","-r",str(fps),"-video_track_timescale","90000",str(dest)]


def timecode(t):
    ms=max(0,round(t*1000))
    h,ms=divmod(ms,3600000); m,ms=divmod(ms,60000); s,ms=divmod(ms,1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def retime_srt(text, start, intervals, speed=1.2):
    """Map source SRT cues through kept intervals and acceleration."""
    def seconds(v):
        h,m,s,ms=map(int,re.split("[:,.]",v))
        return h*3600+m*60+s+ms/1000
    cues=[]
    for block in re.split(r"\n\s*\n",text.replace("\r","").strip()):
        lines=block.splitlines()
        for j,line in enumerate(lines):
            match=re.search(r"(\d+:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d+:\d{2}:\d{2}[,.]\d{3})",line)
            if not match: continue
            ca,cb=map(seconds,match.groups())
            elapsed=0.
            for a,b in intervals:
                lo,hi=max(ca,start+a),min(cb,start+b)
                if hi>lo:
                    cues.append(((elapsed+lo-start-a)/speed,(elapsed+hi-start-a)/speed,"\n".join(lines[j+1:])))
                elapsed+=b-a
            break
    cues.sort()
    return "\n\n".join(f"{i+1}\n{timecode(a)} --> {timecode(b)}\n{txt}" for i,(a,b,txt) in enumerate(cues))+"\n" if cues else ""


def subtitle_ranges(text):
    """Read only timings from an already retimed SRT."""
    def seconds(value):
        h,m,s,ms=map(int,re.split("[:,.]",value))
        return h*3600+m*60+s+ms/1000
    return [(seconds(a),seconds(b)) for a,b in re.findall(
        r"(\d+:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d+:\d{2}:\d{2}[,.]\d{3})",text)]


def hybrid_quiet_ranges(intervals, pauses, captions="", speed=1.2):
    """Map acoustic pauses onto the rendered timeline; protect subtitle cues."""
    mapped=[]
    elapsed=0.
    for a,b in intervals:
        for lo,hi in pauses:
            left,right=max(a,lo+.10),min(b,hi-.10)
            if right>left:
                mapped.append(((elapsed+left-a)/speed,(elapsed+right-a)/speed))
        elapsed+=b-a
    merged=[]
    for a,b in sorted(mapped):
        if merged and a<=merged[-1][1]+.001:
            merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:
            merged.append((a,b))
    for ca,cb in subtitle_ranges(captions):
        lo,hi=max(0,ca-.10),cb+.10
        pieces=[]
        for a,b in merged:
            if b<=lo or a>=hi:
                pieces.append((a,b))
            else:
                if a<lo: pieces.append((a,lo))
                if b>hi: pieces.append((hi,b))
        merged=pieces
    return [(round(a,6),round(b,6)) for a,b in merged if b-a>=.24]


def plan_hybrid(rhythm,duration,fps,quiet,intensity):
    """Beat accents on the existing dialogue timeline; no source jumps."""
    spacing,zoom,ramp=PROFILES[intensity]
    total=round(duration*fps)
    plan=[]
    for e in rhythm.events:
        frame=round(e.time*fps)
        if frame<1 or frame>=total-2:
            continue
        t=frame/fps
        if not (e.beat or e.kind in ("kick","drop") or e.strength>=.70):
            continue
        gap=next(((a,b) for a,b in quiet if a<=t and t+.12<=b),None)
        impact=e.kind=="drop"
        # Drop gets a closer slot than an otherwise ordinary beat.
        if plan and (frame-plan[-1]["frame"])/fps<spacing:
            priority=(impact and plan[-1]["kind"]!="drop") or (gap and not plan[-1]["quiet"] and plan[-1]["kind"]!="drop")
            if not priority:
                continue
            if len(plan)>1 and (frame-plan[-2]["frame"])/fps<spacing*.7:
                continue
            plan.pop()
        amount=zoom*(1.9 if impact else 1.15) if gap else zoom*(1.05 if impact else .72)
        plan.append({"frame":frame,"time":round(t,6),"event_time":e.time,
                     "kind":e.kind,"effect":"impact" if impact and gap else "zoom",
                     "quiet":bool(gap),"zoom":round(amount,4),
                     "glitch":bool(gap and intensity!="Suave" and (impact or e.kind=="snare"))})
    ramps=[(a,b,ramp*1.25) for a,b in quiet if b-a>=.38 and
           any(a<=p["time"]<=b for p in plan)]
    return plan,ramps


def hybrid_video_filter(opt,info,plan,ramps,title=False):
    """Smooth local time map, anchored at pause endpoints; effects on output FPS grid."""
    fps=opt.fps
    w,h=core.dimensions(info,"vertical",opt.resolution)
    vf=[]
    if ramps:
        parts=[f"if(between(T,{a:.6f},{b:.6f}),{r*(b-a)/(2*math.pi):.8f}*sin(2*PI*(T-{a:.6f})/{b-a:.6f}),0)"
               for a,b,r in ramps]
        vf.append("setpts='(T+"+"+".join(parts)+")/TB'")
    vf.append(f"fps={fps}")
    if plan:
        def pulse(p):
            f=p["frame"]
            return f"if(between(on,{f},{f+max(2,round(.32*fps))}),{p['zoom']:.4f}*exp(-(on-{f})/{fps*.10:.4f}),0)"
        z="1+"+"+".join(pulse(p) for p in plan)
        impacts=[p for p in plan if p["effect"]=="impact"]
        def shake(axis):
            if not impacts or opt.intensity=="Suave":
                return ""
            terms=[f"if(between(on,{p['frame']},{p['frame']+round(.13*fps)}),sin((on-{p['frame']})*2.4)*exp(-(on-{p['frame']})/{fps*.05:.4f}),0)" for p in impacts]
            edge="iw" if axis=="x" else "ih"
            return f"+min({edge}/2-{edge}/zoom/2,{edge}*.025)*("+"+".join(terms)+")"
        vf.append(f"zoompan=z='{z}':x='iw/2-iw/zoom/2{shake('x')}':y='ih/2-ih/zoom/2{shake('y')}':d=1:s={w}x{h}:fps={fps}")
        glitches=[p for p in plan if p["glitch"]]
        def windows(items,length):
            return "+".join(f"between(t,{p['time']:.6f},{p['time']+length:.6f})" for p in items)
        if impacts:
            vf.append(f"eq=brightness=.16:contrast=1.16:enable='{windows(impacts,.065)}'")
            vf.append(f"tmix=frames=5:weights='1 2 3 2 1':enable='{windows(impacts,.12)}'")
        if glitches:
            vf.append(f"rgbashift=rh=8:bh=-8:enable='{windows(glitches,.10)}'")
    if title and plan:
        first=next((p for p in plan if p["kind"]=="drop"),plan[0])
        t=first["time"]
        vf.append(f"drawtext=fontfile='{font_file()}':textfile=title.txt:expansion=none:"
                  f"fontsize={round(w*.06)}:fontcolor=white:borderw=2:bordercolor=black:"
                  f"x=(w-tw)/2:y=h*.36:enable='between(t,{t:.6f},{t+1:.6f})'")
    return ",".join(vf)


def voice_pitch_filter(duration, interval=10.0, count=3, effect_length=1.0, semitones=5.5):
    """Brief pitch shifts on the ORIGINAL dialogue: 3 events per 10 s, alternating low/high."""
    if not math.isfinite(duration) or duration <= 0 or interval <= 0 or count <= 0:
        raise ValueError("Duración y frecuencia de cambios de voz no válidas.")
    events=[]
    step=interval/count
    t=.80
    while t < duration:
        end=min(duration,t+effect_length)
        if end-t >= .12:
            semitones_now = -abs(semitones) if len(events)%2==0 else abs(semitones)
            events.append({"start":round(t,4),"end":round(end,4),
                           "semitones":semitones_now,
                           "direction":"grave" if semitones_now<0 else "agudo"})
        t += step
    boundaries={0.0,float(duration)}
    for e in events:
        boundaries.add(e["start"]); boundaries.add(e["end"])
    points=sorted(boundaries)
    segments=[(a,b) for a,b in zip(points,points[1:]) if b-a>=.005]
    parts=[]
    labels=[]
    split_outputs="".join(f"[voice_src{i}]" for i in range(len(segments)))
    parts.append(f"[voice_in]asplit={len(segments)}{split_outputs}")
    for i,(a,b) in enumerate(segments):
        active=next((e for e in events if e["start"] <= a+.0001 and e["end"] >= b-.0001),None)
        label=f"vp{i}"
        filters=[f"atrim=start={a:.6f}:end={b:.6f}","asetpts=PTS-STARTPTS"]
        if active:
            factor=2**(active["semitones"]/12)
            filters += [f"asetrate=48000*{factor:.9f}","aresample=48000",
                        f"atempo={1/factor:.9f}"]
        filters.append("aformat=sample_rates=48000:channel_layouts=stereo")
        parts.append(f"[voice_src{i}]{','.join(filters)}[{label}]")
        labels.append(f"[{label}]")
    graph=";".join(parts)+";"+"".join(labels)+f"concat=n={len(labels)}:v=0:a=1[voice]"
    return graph,events


def hybrid_music_volume(base,quiet):
    """Smooth music lift in quiet passages; never mute/change the programme."""
    target=min(.90,max(base,base*3.8))
    if not quiet or target<=base:
        return f"{base:.6f}"
    pulses=[]
    for a,b in quiet:
        fade=min(.15,(b-a)/3)
        pulses.append(f"if(between(t,{a:.6f},{b:.6f}),min(1,min((t-{a:.6f})/{fade:.6f},({b:.6f}-t)/{fade:.6f})),0)")
    return f"{base:.6f}+{target-base:.6f}*("+"+".join(pulses)+")"


def export_edit(ffmpeg, ffprobe, video, music, dest, opt, run=None, progress=lambda s:None):
    """Create one verified edit and a JSON audit sidecar. No overwrite."""
    opt.validate()
    run=run or Runner()
    video,music,dest=map(lambda p:Path(p).resolve(),(video,music,dest))
    if not video.is_file() or not music.is_file():
        raise ValueError("Selecciona un vídeo y una pista musical locales.")
    if dest.suffix.lower()!=".mp4" or dest.exists() or dest.with_suffix(".edit.json").exists():
        raise ValueError("Selecciona una salida MP4 nueva.")
    info=core.probe_media(ffprobe,video)
    video_data=probe(ffprobe,video,run)
    video_stream=next(s for s in video_data["streams"] if s["index"]==info["video_index"])
    stream_duration=video_stream.get("duration")
    if stream_duration and stream_duration!="N/A":
        info["duration"]=min(info["duration"],float(stream_duration))
    audio=probe(ffprobe,music,run)
    if not any(s["codec_type"]=="audio" for s in audio["streams"]):
        raise ValueError("La pista musical no contiene audio.")
    available=float(audio["format"]["duration"])-opt.music_start
    source_available=info["duration"]-opt.video_start
    duration=min(opt.duration,available,source_available)
    if duration<3:
        raise ValueError("Se necesitan al menos tres segundos de vídeo y música.")
    dest.parent.mkdir(parents=True,exist_ok=True)
    report={"mode":opt.mode,"options":asdict(opt),"video":video.name,"music":music.name,
            "license":opt.license_note,"analysis":"local, heuristic","fps":opt.fps}
    with tempfile.TemporaryDirectory(prefix="autoshort_edit_",dir=dest.parent) as folder:
        tmp=Path(folder)
        out=tmp/"final.mp4"
        if opt.mode=="Cool Edit":
            progress("Analizando golpes, tempo y energía…")
            duration=math.floor(duration*opt.fps)/opt.fps
            rhythm=analyze_music(ffmpeg,music,opt.music_start,duration,run)
            progress("Buscando cambios visuales y movimiento…")
            scan=min(source_available,MAX_SCAN,max(duration,duration*3))
            motion=scan_video(ffmpeg,video,info,opt.video_start,scan,run)
            shots=plan_shots(rhythm,duration,opt.fps,opt.video_start,scan,motion,opt.intensity)
            if opt.title: (tmp/"title.txt").write_text(opt.title[:100],encoding="utf-8")
            title_index=next((i for i,s in enumerate(shots) if s.effect=="drop"),1 if len(shots)>1 else 0)
            for i,shot in enumerate(shots):
                progress(f"Renderizando plano {i+1}/{len(shots)} · {shot.effect}")
                segment=tmp/f"shot{i:03}.mp4"
                run(shot_command(ffmpeg,video,info,shot,opt,segment,bool(opt.title and i==title_index)),cwd=tmp)
                segment_stream=next(s for s in probe(ffprobe,segment,run)["streams"] if s["codec_type"]=="video")
                if int(segment_stream["nb_frames"])!=shot.end_frame-shot.start_frame:
                    raise RuntimeError("Un plano no contiene la cantidad de fotogramas planificada.")
            (tmp/"shots.txt").write_text("".join(f"file 'shot{i:03}.mp4'\n" for i in range(len(shots))),encoding="utf-8")
            progress("Uniendo planos y normalizando música…")
            run([ffmpeg,"-v","error","-y","-f","concat","-safe","0","-i","shots.txt",
                 "-ss",str(opt.music_start),"-i",str(music),"-map","0:v:0","-map","1:a:0",
                 "-c:v","copy","-af","loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
                 "-c:a","aac","-b:a","192k","-ac","2","-t",f"{duration:.9f}",
                 "-movflags","+faststart",str(out)],cwd=tmp)
            report.update(bpm=rhythm.bpm,events=[asdict(e) for e in rhythm.events],
                          tempo_changes=rhythm.tempo_changes,transitions=rhythm.transitions,
                          scene_candidates=[round(t,3) for t,v in motion if v>=.18],
                          shots=[asdict(s) for s in shots],
                          max_cut_grid_error_ms=1000*max((abs(s.start_frame/opt.fps-s.event_time) for s in shots if s.event_time is not None),default=0))
        else:
            if not info["audio"]:
                raise ValueError("El modo conversacional o híbrido requiere audio original.")
            progress("Detectando silencios y preparando conversación…")
            length=min(source_available,opt.duration*1.2)
            hybrid=opt.mode=="Híbrido"
            relative=core.detect_audio_pauses(ffmpeg,video,length,min_silence=1.0,start_at=opt.video_start)
            config=core.Settings("vertical",opt.resolution,False,False,False,3,"crop",
                quality=opt.quality,visual="Natural",remove_silence=True,normalize_audio=True,
                sound_effects=False,effect_dvd_bounce=False,original_pitch=False,kinetic_lines=False,
                silence_keep=1.2 if hybrid else .25)
            intervals=core.align_intervals_to_frames(core.build_keep_intervals(length,relative,
                config.silence_min,config.silence_keep,config.silence_margin),info["fps"])
            duration=core.kept_duration(intervals)/1.2
            # The bed ends naturally if the track is shorter; do not chop the speech.
            clean=tmp/"conversation.mp4"
            run(core.render_command(ffmpeg,video,info,opt.video_start,opt.video_start+length,
                config,[],clean,audio_pauses=relative,legacy_accents=False))
            core.verify_output(ffprobe,clean,info,config,core.kept_duration(intervals)/1.2)
            vf=f"fps={opt.fps}"
            captions=""
            captions_source=Path(opt.subtitles).read_text(encoding="utf-8-sig") if opt.subtitles else ""
            if not captions_source:
                sub=next((s for s in video_data["streams"]
                          if s["codec_type"]=="subtitle" and s["codec_name"] in ("subrip","ass","ssa","mov_text","webvtt")),None)
                if sub:
                    captions_source=run([ffmpeg,"-v","error","-i",str(video),"-map",f"0:{sub['index']}","-c:s","srt","-f","srt","-"]).decode("utf-8-sig","replace")
            if captions_source:
                captions=retime_srt(captions_source,opt.video_start,intervals)
            bed_filter=f"volume={opt.music_volume}"
            pitch_graph=""
            if hybrid:
                progress("Sincronizando efectos Phonk y cambios de tono en las voces originales…")
                # A separate low-energy scan also captures pauses too short to trim.
                pauses=core.detect_audio_pauses(ffmpeg,video,length,min_silence=.30,start_at=opt.video_start)
                quiet=hybrid_quiet_ranges(intervals,pauses,captions)
                rhythm=analyze_music(ffmpeg,music,opt.music_start,min(duration,available),run)
                accents,ramps=plan_hybrid(rhythm,duration,opt.fps,quiet,opt.intensity)
                pitch_graph,pitch_events=voice_pitch_filter(duration,interval=6.0,count=1,effect_length=1.0,semitones=5.5)
                if opt.title: (tmp/"title.txt").write_text(opt.title[:100],encoding="utf-8")
                vf=hybrid_video_filter(opt,info,accents,ramps,bool(opt.title))
                bed_filter=("loudnorm=I=-15:TP=-2:LRA=11,aresample=48000,"
                            f"volume='{hybrid_music_volume(opt.music_volume,quiet)}':eval=frame")
                report.update(bpm=rhythm.bpm,events=[asdict(e) for e in rhythm.events],
                              accents=accents,quiet_intervals=quiet,velocity_intervals=ramps,
                              tempo_changes=rhythm.tempo_changes,transitions=rhythm.transitions,
                              dialogue_preserved=True,voice_pitch_events=pitch_events,
                              voice_pitch_policy="1 cambio cada 6 s, alternando grave/agudo, audio original")
            if captions:
                (tmp/"captions.srt").write_text(captions,encoding="utf-8")
                vf+=",subtitles=filename=captions.srt:force_style='FontSize=16,Outline=2,MarginV=22'"
                report["subtitles"]="retimed and burned"
            preset,crf=core.QUALITY_PROFILES[opt.quality]
            tail=f",apad=pad_dur=0.2,atrim=duration={duration:.9f}" if hybrid else ""
            progress("Mezclando voz, música y subtítulos…")
            run([ffmpeg,"-v","error","-y","-i",str(clean),"-ss",str(opt.music_start),"-i",str(music),
                 "-filter_complex",(f"[0:a]asplit=1[voice_in];{pitch_graph};"
                 if hybrid else "[0:a]aformat=sample_rates=48000:channel_layouts=stereo[voice];")
                 +f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,{bed_filter}[bed];"
                 f"[voice][bed]amix=normalize=0:duration=first,alimiter=limit=.95:level=0:latency=1{tail}[a]",
                 "-map","0:v:0","-map","[a]","-vf",vf,"-c:v","libx264","-preset",preset,"-crf",str(crf),
                 "-threads","3","-c:a","aac","-b:a","192k","-t",f"{duration:.9f}","-movflags","+faststart",str(out)],cwd=tmp)
            report["kept_intervals"]=intervals
        data=probe(ffprobe,out,run)
        v=next(s for s in data["streams"] if s["codec_type"]=="video")
        a=next(s for s in data["streams"] if s["codec_type"]=="audio")
        w,h=core.dimensions(info,"vertical",opt.resolution)
        actual=float(data["format"]["duration"])
        if (v["width"],v["height"],v["codec_name"],a["codec_name"])!=(w,h,"h264","aac") or abs(actual-duration)>2/opt.fps+.03:
            raise RuntimeError("La exportación no coincide con el formato o la duración previstos.")
        vd,ad=float(v["duration"]),float(a["duration"])
        if opt.mode=="Cool Edit" and int(v["nb_frames"])!=round(duration*opt.fps):
            raise RuntimeError("El número total de fotogramas no coincide con la línea temporal.")
        if abs(float(v.get("start_time",0))-float(a.get("start_time",0)))>2/opt.fps+.03:
            raise RuntimeError("Las pistas no empiezan juntas.")
        if abs(vd-ad)>2/opt.fps+.03:
            raise RuntimeError("Desfase entre audio y vídeo.")
        n,d=map(int,v["avg_frame_rate"].split("/"))
        if abs(n/d-opt.fps)>.05: raise RuntimeError("FPS incorrectos.")
        report["duration"]=actual
        report["verified_format"]={"width":w,"height":h,"fps":opt.fps,"video":"h264","audio":"aac","av_difference":abs(vd-ad)}
        # Publish only after verification; a temporary directory prevents partial outputs.
        if dest.exists() or dest.with_suffix(".edit.json").exists(): raise FileExistsError(dest)
        audit=tmp/"audit.json"
        audit.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        os.replace(audit,dest.with_suffix(".edit.json"))
        try: os.replace(out,dest)
        except OSError:
            dest.with_suffix(".edit.json").unlink(missing_ok=True)
            raise
    return report
