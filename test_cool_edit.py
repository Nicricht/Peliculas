import json
import math
import shutil
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from dataclasses import replace

import cool_edit as ce

try:
    import numpy as np
except ImportError:
    np=None


def percussion(seconds=8, change=False, drop=False):
    """Generated diagnostic impulses, not a piece of music."""
    time=np.arange(round(seconds*ce.SR))/ce.SR
    samples=np.zeros_like(time)
    beats=list(np.arange(.25,seconds,.5))
    if change: beats=list(np.arange(.25,seconds/2,.5))+list(np.arange(seconds/2+.25,seconds,.4))
    for beat in beats:
        t=time-beat
        take=(t>=0)&(t<.11)
        amp=.06 if drop and beat<seconds/2 else .65
        samples[take]+=amp*np.sin(2*np.pi*65*t[take])*np.exp(-35*t[take])
    return samples,beats


@unittest.skipUnless(np is not None,"NumPy requerido para análisis musical")
class AnalysisTests(unittest.TestCase):
    def test_known_pulse_precision(self):
        y,beats=percussion()
        rhythm=ce.analyze_pcm(y)
        self.assertAlmostEqual(rhythm.bpm,120,delta=3)
        measured=[e.time for e in rhythm.events if e.beat]
        self.assertGreaterEqual(len(measured),len(beats)-1)
        self.assertLess(max(min(abs(b-m) for m in measured) for b in beats),.025)
        self.assertFalse(any(e.kind=="drop" for e in rhythm.events))
        self.assertTrue(all(0<=e.strength<=1 for e in rhythm.events))

    def test_energy_drop(self):
        y,_=percussion(12,drop=True)
        r=ce.analyze_pcm(y)
        drops=[e.time for e in r.events if e.kind=="drop"]
        self.assertTrue(any(abs(t-6.25)<.05 for t in drops),drops)
        self.assertTrue(r.transitions)

    def test_variable_tempo(self):
        y,_=percussion(24,change=True)
        r=ce.analyze_pcm(y)
        tempos=[v for _,v in r.tempo_changes]
        self.assertTrue(any(abs(v-120)<5 for v in tempos),tempos)
        self.assertTrue(any(abs(v-150)<5 for v in tempos),tempos)

    def test_snare_heuristic(self):
        rng=np.random.default_rng(42)
        y=np.zeros(ce.SR*5)
        for b in np.arange(.3,5,.5):
            at=int(b*ce.SR)
            noise=rng.normal(size=1000)*np.exp(-np.arange(1000)/250)*.2
            y[at:at+1000]+=noise
        r=ce.analyze_pcm(y)
        self.assertTrue(any(e.kind=="snare" for e in r.events))

    def test_no_pulse_no_invented_beat(self):
        r=ce.analyze_pcm(np.zeros(ce.SR*5))
        self.assertEqual(r.bpm,0)
        self.assertFalse(r.events)
        with self.assertRaises(ValueError):
            ce.plan_shots(r,5,30,0,10,[],"Suave")

    def test_plan_cut_grid_and_ranges(self):
        y,_=percussion(12)
        r=ce.analyze_pcm(y)
        for fps in (30,60):
            plans=[]
            for intensity in ce.PROFILES:
                shots=ce.plan_shots(r,12,fps,3,24,[(9,.5),(15,.4)],intensity)
                plans.append(shots)
                self.assertEqual(shots[0].start_frame,0)
                self.assertEqual(shots[-1].end_frame,12*fps)
                self.assertTrue(all(a.end_frame==b.start_frame for a,b in zip(shots,shots[1:])))
                for s in shots:
                    self.assertGreater(s.end_frame,s.start_frame)
                    self.assertGreaterEqual(s.source_start,3)
                    self.assertLessEqual(s.source_start+s.source_length,27.0001)
                    if s.event_time is not None:
                        self.assertLessEqual(abs(s.start_frame/fps-s.event_time),.5/fps+1e-9)
            self.assertLess(len(plans[0]),len(plans[-1]))
            self.assertTrue(any(s.repeat for s in plans[-1]))

    def test_drop_priority(self):
        r=ce.Rhythm(120,(ce.Event(1,1,"kick",True),ce.Event(1.3,1,"drop",True),ce.Event(3,1,"kick",True)),())
        shots=ce.plan_shots(r,4,30,0,10,[],"Equilibrada")
        self.assertTrue(any(s.effect=="drop" and s.start_frame==39 for s in shots))


class OtherTests(unittest.TestCase):
    def test_srt_retime_after_cut_and_speed(self):
        srt="1\n00:00:01,000 --> 00:00:05,000\nHola\n\n2\n00:00:07,000 --> 00:00:08,200\nAdiós"
        result=ce.retime_srt(srt,0,[(0,2),(4,9)])
        self.assertIn("00:00:00,833 --> 00:00:01,667",result)
        self.assertIn("00:00:01,667 --> 00:00:02,500",result)
        self.assertIn("00:00:04,167 --> 00:00:05,167",result)
        self.assertIn("Adiós",result)

    def test_hybrid_quiet_mapping_protects_captions(self):
        quiet=ce.hybrid_quiet_ranges([(0,2),(4,7)],[(1,5)],
                   "1\n00:00:01,500 --> 00:00:01,900\nVoz")
        self.assertTrue(quiet)
        self.assertTrue(all(b<=1.4 or a>=2.0 for a,b in quiet),quiet)
        self.assertTrue(all(a>=0 and b<=5/1.2 for a,b in quiet))

    def test_hybrid_beat_plan_has_safe_ramps(self):
        rhythm=ce.Rhythm(120,(ce.Event(.5,1,"kick",True),ce.Event(2,1,"drop",True),
                             ce.Event(4,1,"drop",True)),())
        plan,ramps=ce.plan_hybrid(rhythm,6,30,[(1.6,3)],"Equilibrada")
        self.assertEqual([p["frame"] for p in plan],[15,60,120])
        self.assertEqual([p["effect"] for p in plan],["zoom","impact","zoom"])
        self.assertEqual(len(ramps),1)
        self.assertEqual(ramps[0][:2],(1.6,3))
        self.assertFalse(plan[-1]["quiet"])
        self.assertFalse(ce.plan_hybrid(ce.Rhythm(0,(),()),6,30,[],"Suave")[0])

    def test_original_voice_pitch_changes_every_six_seconds(self):
        graph,events=ce.voice_pitch_filter(20,interval=6.0,count=1,
                                           effect_length=1.0,semitones=5.5)
        self.assertEqual(len(events),4)
        self.assertEqual([e["direction"] for e in events],
                         ["grave","agudo","grave","agudo"])
        self.assertAlmostEqual(events[1]["start"]-events[0]["start"],6.0,places=3)
        self.assertTrue(all(e["semitones"] in (-5.5,5.5) for e in events))
        self.assertIn("asetrate=48000*",graph)
        self.assertIn("atempo=",graph)
        self.assertIn("concat=n=",graph)

    def test_license_and_validation(self):
        with self.assertRaises(ValueError): ce.Options().validate()
        with self.assertRaises(ValueError): ce.Options(license_note="own",fps=25).validate()
        ce.Options(license_note="Pista propia").validate()

    def test_cancel_before_process(self):
        event=threading.Event()
        event.set()
        with self.assertRaises(InterruptedError):
            ce.Runner(event)(["not-a-command"])


@unittest.skipUnless(np is not None and shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg y NumPy requeridos")
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory()
        cls.root=Path(cls.temp.name)
        cls.source=cls.root/"source.mp4"
        cls.music=cls.root/"test beats.wav"
        cls.run_cmd=ce.Runner()
        cls.run_cmd(["ffmpeg","-v","error","-y","-f","lavfi","-i","testsrc2=s=320x180:r=30:d=10",
            "-f","lavfi","-i","aevalsrc=if(between(t\\,2\\,4)\\,0\\,0.15*sin(2*PI*440*t)):s=48000:d=10",
            "-c:v","libx264","-preset","ultrafast","-c:a","aac",str(cls.source)])
        samples,_=percussion(10,drop=True)
        with wave.open(str(cls.music),"wb") as f:
            f.setparams((1,2,ce.SR,0,"NONE","not compressed"))
            f.writeframes((samples*32767).astype("<i2").tobytes())
    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_cool_exports_frame_exact_and_licensed(self):
        for res,fps in (("720",30),("1080",60)):
            with self.subTest(res=res,fps=fps):
                dest=self.root/f"cool{fps}.mp4"
                opt=ce.Options(duration=5,fps=fps,resolution=res,intensity="Intensa",license_note="Test propio",title="TEST")
                report=ce.export_edit("ffmpeg","ffprobe",self.source,self.music,dest,opt)
                self.assertTrue(dest.is_file())
                audit=json.loads(dest.with_suffix(".edit.json").read_text())
                self.assertEqual(audit["license"],"Test propio")
                self.assertEqual(report["verified_format"]["fps"],fps)
                self.assertEqual(report["verified_format"]["width"],int(res))
                self.assertLessEqual(report["max_cut_grid_error_ms"],500/fps+1e-6)
                self.assertLess(report["verified_format"]["av_difference"],.075)
                self.assertEqual(report["shots"][-1]["end_frame"],5*fps)
                with self.assertRaises(ValueError):
                    ce.export_edit("ffmpeg","ffprobe",self.source,self.music,dest,opt)

    def test_conversation_with_subtitles_and_music(self):
        srt=self.root/"dialogue.srt"
        srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nTexto de prueba\n\n2\n00:00:04,100 --> 00:00:05,500\nSegundo texto",encoding="utf8")
        opt=ce.Options(duration=6,resolution="720",mode="Conversacional",license_note="Test propio",subtitles=str(srt))
        dest=self.root/"conversation.mp4"
        report=ce.export_edit("ffmpeg","ffprobe",self.source,self.music,dest,opt)
        self.assertEqual(report["subtitles"],"retimed and burned")
        self.assertGreater(len(report["kept_intervals"]),1)
        self.assertLess(report["duration"],6)
        self.assertTrue(dest.is_file())

    def test_hybrid_exports_dialogue_music_effects_and_subtitles(self):
        srt=self.root/"hybrid.srt"
        srt.write_text("1\n00:00:00,300 --> 00:00:01,500\nAntes\n\n2\n00:00:04,300 --> 00:00:05,500\nDespués",encoding="utf8")
        opt=ce.Options(duration=7,resolution="720",mode="Híbrido",intensity="Intensa",
                       license_note="Test propio",subtitles=str(srt),title="TEST")
        dest=self.root/"hybrid.mp4"
        report=ce.export_edit("ffmpeg","ffprobe",self.source,self.music,dest,opt)
        self.assertTrue(report["dialogue_preserved"])
        self.assertEqual(report["subtitles"],"retimed and burned")
        self.assertGreater(len(report["accents"]),0)
        self.assertTrue(report["quiet_intervals"])
        self.assertTrue(report["velocity_intervals"])
        self.assertTrue(any(p["quiet"] for p in report["accents"]))
        self.assertGreater(len(report["kept_intervals"]),1)
        self.assertLess(report["verified_format"]["av_difference"],.075)
        # Both the original diagnostic 440-Hz tone and rhythmic 65-Hz bed survive.
        raw=self.run_cmd(["ffmpeg","-v","error","-i",str(dest),"-t","1.5","-vn","-ac","1","-ar","22050","-f","f32le","-"])
        x=np.frombuffer(raw,dtype="<f4")
        spec=np.abs(np.fft.rfft(x*np.hanning(len(x))))
        freq=np.fft.rfftfreq(len(x),1/22050)
        self.assertGreater(float(spec[(freq>430)&(freq<450)].max()),1)
        self.assertGreater(float(spec[(freq>45)&(freq<90)].max()),.1)

    def test_hybrid_keeps_audio_after_short_music(self):
        opt=ce.Options(duration=7,resolution="720",mode="Híbrido",
                       music_start=6,license_note="Test propio")
        dest=self.root/"hybrid_short_music.mp4"
        report=ce.export_edit("ffmpeg","ffprobe",self.source,self.music,dest,opt)
        self.assertGreater(report["duration"],4.5)
        self.assertTrue(report["dialogue_preserved"])
        self.assertLess(report["verified_format"]["av_difference"],.075)

    def test_each_effect_renders(self):
        info=ce.core.probe_media("ffprobe",self.source)
        for i,effect in enumerate(("drop","glitch","wipe","soft","zoom")):
            dest=self.root/f"effect_{effect}.mp4"
            shot=ce.Shot(0,15,0,0.6,effect,0,.25)
            opt=ce.Options(resolution="720",license_note="Test propio",intensity="Intensa")
            self.run_cmd(ce.shot_command("ffmpeg",self.source,info,shot,opt,dest),cwd=self.root)
            stream=ce.probe("ffprobe",dest,self.run_cmd)["streams"][0]
            self.assertEqual(int(stream["nb_frames"]),15)
