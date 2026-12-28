import array
import math
import subprocess
import json
import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import main


class PlanningTests(unittest.TestCase):
    def test_full_coverage(self):
        for duration in (0.1, 12, 60, 61, 124.5, 600):
            for mode in ("fixed", "scene", "adaptive"):
                plan = main.build_cut_plan(duration, 60, mode, [53,105,167,230],8)
                self.assertEqual(plan[0][0],0)
                self.assertEqual(plan[-1][1],duration)
                self.assertTrue(all(a<b for a,b in plan))
                self.assertTrue(all(b==c for (_,b),(c,_) in zip(plan,plan[1:])))

    def test_scene_near_target(self):
        self.assertEqual(main.build_cut_plan(124,60,"scene",[57,120],8)[0],(0,57))

    def test_highlights_nonoverlapping(self):
        plan=main.build_highlights(200,30,[80,81,82,83,84],{t:(-10 if 70<t<90 else -35) for t in range(200)},3)
        self.assertLessEqual(len(plan),3)
        self.assertTrue(all(0<=a<b<=200 for a,b in plan))
        self.assertTrue(all(b<=c for (_,b),(c,_) in zip(plan,plan[1:])))
        self.assertTrue(any(a<=80<b for a,b in plan))

    def test_sparse_effects(self):
        times=main.effect_times(0,60,15,[6,19,36])
        self.assertEqual(times, [15.0,30.0,45.0])
        self.assertTrue(all(b-a>=11 for a,b in zip(times,times[1:])))


class SoundEffectTests(unittest.TestCase):
    def test_pitch_is_only_on_programme(self):
        graph = main.mixed_audio_graph("[0:a:0]", False, 12, pitch=True)
        programme, sfx = graph.split(";[1:a:0]", 1)
        self.assertIn("asetrate=37084", programme)
        self.assertIn("asetrate=52444", programme)
        self.assertNotIn("asetrate", sfx)
        self.assertIn("aloop=loop=-1:size=44100", sfx)
        self.assertIn("[original][sfxloop]amix", sfx)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg requerido")
    def test_original_pitch_frequency_and_timing(self):
        duration = 12
        graph = main.programme_audio_graph("[0:a:0]", False, duration, True, "[aout]")
        raw = subprocess.check_output(["ffmpeg","-v","error","-f","lavfi","-i",
            "sine=frequency=440:sample_rate=44100:duration=14.4",
            "-filter_complex",graph,"-map","[aout]","-ac","1","-f","f32le","-"])
        pcm = array.array("f", raw)
        self.assertEqual(len(pcm), 44100*duration)
        for a,b,semitones in main.pitch_sections(duration):
            i,j = int((a+.2)*44100),int((b-.2)*44100)
            crossings = sum(x<0<=y for x,y in zip(pcm[i:j-1],pcm[i+1:j]))
            hz=crossings*44100/(j-i)
            self.assertAlmostEqual(hz,440*2**(semitones/12),delta=6)

    def test_selected_asset_is_present_and_unchanged(self):
        self.assertTrue(main.SFX_ASSET.is_file())
        self.assertEqual(hashlib.sha256(main.SFX_ASSET.read_bytes()).hexdigest(),
                         "ccdbb8cfbb4f2272a5b7ef8edb111e24ec25213c9ccf9f971a75330f28b8d9ab")

class ResumeSessionTests(unittest.TestCase):
    def test_matching_manifest_allows_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            video=root/"source.mp4"
            video.write_bytes(b"source-video")
            output=root/"output"
            output.mkdir()
            settings=main.Settings("vertical","720",False,True,True,3,"crop")
            plan=[(0.0,60.0),(60.0,120.0)]
            manifest=main.export_manifest_path(video,output)
            manifest.write_text(__import__("json").dumps({"session":main.export_session_data(video,plan,settings),"completed":{}}),encoding="utf-8")
            self.assertTrue(main.matching_export_session(video,output,plan,settings))

    def test_changed_settings_reject_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            video=root/"source.mp4"
            video.write_bytes(b"source-video")
            output=root/"output"
            output.mkdir()
            original=main.Settings("vertical","720",False,True,True,3,"crop")
            changed=main.Settings("vertical","1080",False,True,True,3,"crop")
            plan=[(0.0,60.0)]
            main.export_manifest_path(video,output).write_text(
                __import__("json").dumps({"session":main.export_session_data(video,plan,original),"completed":{}}),encoding="utf-8")
            self.assertFalse(main.matching_export_session(video,output,plan,changed))

    def test_old_renderer_session_rejects_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            video=root/"source.mp4"
            video.write_bytes(b"source")
            settings=main.Settings("original","720",False,False,False,5,"crop")
            plan=[(0,60)]
            legacy=main.export_session_data(video,plan,settings)
            legacy.pop("render_version")
            main.export_manifest_path(video,root).write_text(json.dumps(legacy),encoding="utf-8")
            self.assertFalse(main.matching_export_session(video,root,plan,settings))

    def test_worker_does_not_reuse_unrecorded_old_mp4_after_interruption(self):
        import queue
        import threading
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            video=root/"source.mp4"
            video.write_bytes(b"source")
            settings=main.Settings("original","720",False,False,False,5,"crop",
                                   remove_silence=False,visual="Sin mejora")
            plan=[(0,3),(3,6)]
            info={"audio":True,"fps":"12/1"}
            old=root/"source_short_002.mp4"
            old.write_bytes(b"old")
            app=SimpleNamespace(ffmpeg="ffmpeg",ffprobe="ffprobe",events=queue.Queue(),
                                cancel_requested=threading.Event(),pause_requested=threading.Event())
            rendered=[]
            def execute(command, callback):
                path=Path(command[-1])
                path.write_bytes(b"new")
                rendered.append(path.name)
                if len(rendered)==1:
                    app.pause_requested.set()
            app.execute_export=execute
            with patch.object(main,"render_command",side_effect=lambda *a,**kw:[str(a[7])]), \
                 patch.object(main,"verify_output"):
                main.AutoShortApp.export_worker(app,video,root,plan,info,[],settings)
                self.assertEqual(rendered,["source_short_001.partial.mp4"])
                self.assertEqual(old.read_bytes(),b"old")
                app.pause_requested.clear()
                main.AutoShortApp.export_worker(app,video,root,plan,info,[],settings)
                self.assertEqual(rendered,["source_short_001.partial.mp4","source_short_002.partial.mp4"])
                self.assertEqual(old.read_bytes(),b"new")
                main.AutoShortApp.export_worker(app,video,root,plan,info,[],settings)
                self.assertEqual(len(rendered),2)

    def test_missing_manifest_rejects_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            video=root/"source.mp4"
            video.write_bytes(b"source-video")
            output=root/"output"
            output.mkdir()
            settings=main.Settings("vertical","720",False,True,True,3,"crop")
            self.assertFalse(main.matching_export_session(video,output,[(0.0,60.0)],settings))

class DialogueCutTests(unittest.TestCase):
    def test_cuts_inside_pause_not_in_dialogue(self):
        plan = main.build_dialogue_cut_plan(
            130, 60, [(58, 60), (119, 122)], tolerance=12)
        self.assertEqual(len(plan), 3)
        self.assertAlmostEqual(plan[0][1], 59)
        self.assertAlmostEqual(plan[1][0], 59)
        self.assertAlmostEqual(plan[-1][1], 130)

    def test_no_pause_never_forces_cut_at_target(self):
        plan = main.build_dialogue_cut_plan(130, 60, [], tolerance=12)
        self.assertEqual(plan, [(0.0, 130)])

    def test_pause_far_after_target_extends_segment(self):
        plan = main.build_dialogue_cut_plan(
            150, 60, [(75, 77), (140, 143)], tolerance=5)
        self.assertAlmostEqual(plan[0][1], 76)

    def test_short_pauses_are_ignored(self):
        plan = main.build_dialogue_cut_plan(
            130, 60, [(59, 59.2)], tolerance=12)
        self.assertEqual(plan, [(0.0, 130)])

    def test_pauses_under_half_second_are_not_cut_points(self):
        plan = main.build_dialogue_cut_plan(
            130, 60, [(59, 59.49)], tolerance=12)
        self.assertEqual(plan, [(0.0, 130)])

    def test_half_second_pause_is_valid_cut_point(self):
        plan = main.build_dialogue_cut_plan(
            130, 60, [(59, 59.5)], tolerance=12)
        self.assertEqual(len(plan), 2)
        self.assertAlmostEqual(plan[0][1], 59.25)



class SilenceRemovalTests(unittest.TestCase):
    def test_long_silence_is_shortened_to_quarter_second(self):
        kept=main.build_keep_intervals(10,[(2,5)],1.0,.25)
        self.assertEqual(kept,[(0.0,2.25),(5.0,10.0)])
        self.assertAlmostEqual(main.kept_duration(kept),7.25)

    def test_short_pauses_are_preserved(self):
        kept=main.build_keep_intervals(10,[(2,2.7)],1.0,.25)
        self.assertEqual(kept,[(0.0,10.0)])

    def test_safety_margin_is_preserved_on_both_sides(self):
        kept=main.build_keep_intervals(10,[(2,5)],1.0,.25,.10)
        self.assertEqual(kept,[(0.0,2.35),(4.9,10.0)])

    def test_intervals_are_aligned_to_source_frames(self):
        aligned=main.align_intervals_to_frames([(0,2.33),(3.92,6)],"12/1")
        self.assertAlmostEqual(aligned[0][1],28/12)
        self.assertAlmostEqual(aligned[1][0],47/12)

    def test_background_audio_threshold_is_configurable(self):
        with patch.object(main.subprocess, "Popen") as popen:
            process=popen.return_value.__enter__.return_value
            process.stderr=[]
            process.wait.return_value=0
            main.detect_audio_pauses("ffmpeg","video.mp4",12,noise_db=-28,min_silence=1.5)
            command=popen.call_args.args[0]
            self.assertIn("silencedetect=noise=-28dB:d=1.5",command)

    def test_multiple_long_silences_keep_video_audio_alignment(self):
        kept=main.build_keep_intervals(20,[(2,4),(8,11)],1.0,.25)
        self.assertEqual(kept,[(0.0,2.25),(4.0,8.25),(11.0,20.0)])
        self.assertAlmostEqual(main.kept_duration(kept),15.5)

    def test_render_command_trims_video_and_audio_together(self):
        info={"video_index":0,"width":320,"height":180,"fps":"12","audio":True,"color_transfer":None}
        settings=main.Settings("original","720",False,False,False,5,"crop",silence_margin=0)
        command=main.render_command("ffmpeg","input.mp4",info,0,10,settings,[],"output.mp4",audio_pauses=[(2,5)])
        graph=command[command.index("-filter_complex")+1]
        self.assertIn("trim=start=0.000000:end=2.250000",graph)
        self.assertIn("atrim=start=0.000000:end=2.250000",graph)
        self.assertIn("concat=n=2:v=1:a=1",graph)
        self.assertIn("[acat]aformat=",graph)
        self.assertIn("[original][sfxloop]amix",graph)
        self.assertIn("[aout]",command)

class VisualTests(unittest.TestCase):
    def test_adaptive_conservative(self):
        clean, finish = main.visual_filters("Adaptativo")
        self.assertEqual(clean, [])
        self.assertTrue(finish[-1].startswith("cas="))
        restore, finish = main.visual_filters("Adaptativo", metrics={
            "block": 18, "blur": 7, "signalstats.YLOW": 65,
            "signalstats.YHIGH": 140})
        self.assertTrue(restore[0].startswith("deblock="))
        self.assertTrue(finish[0].startswith("eq="))
        self.assertIn("strength=0.100", finish[-1])

    def test_restoration_and_off(self):
        restore, finish = main.visual_filters("Restauración")
        self.assertEqual([f.split("=")[0] for f in restore],
                         ["deblock", "hqdn3d", "deband"])
        self.assertEqual(main.visual_filters("Sin mejora", denoise=True, deband=True), ([], []))
        self.assertEqual(main.visual_filters("Adaptativo", hdr=True), ([], []))

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg absent")
class IntegrationTests(unittest.TestCase):
    def test_scene_audio_and_render(self):
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder)
            source=folder/"source.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=red:s=320x180:r=12:d=6",
                              "-f","lavfi","-i","color=c=blue:s=320x180:r=12:d=6",
                              "-f","lavfi","-i","sine=frequency=440:duration=12",
                              "-filter_complex","[0:v][1:v]concat=n=2:v=1:a=0[v]","-map","[v]","-map","2:a",
                              "-c:v","libx264","-c:a","aac",str(source)])
            info=main.probe_media("ffprobe",source)
            scenes,levels=main.analyze_signals("ffmpeg",source,info,True,threshold=.15)
            self.assertTrue(any(abs(t-6)<.2 for t in scenes),scenes)
            self.assertTrue(levels)
            for fmt,mode,zoom,glitch in (("vertical","crop",True,True),("vertical","fit",False,True),
                                         ("original","crop",True,False),("vertical","smart",False,False)):
                with self.subTest(fmt=fmt,mode=mode):
                    settings=main.Settings(fmt,"720",True,zoom,glitch,5,mode)
                    output=folder/f"{fmt}-{mode}.mp4"
                    anchors=[(0,.2),(6,.8)] if mode=="smart" else None
                    main.run_capture(main.render_command("ffmpeg",source,info,0,12,settings,scenes,output,anchors))
                    main.verify_output("ffprobe",output,info,settings,12/1.20)
            settings = main.Settings("vertical","720",False,True,True,5,"crop",
                                     visual="Cinematográfico",normalize_audio=True)
            comparison = folder/"compare-effects.mp4"
            main.run_capture(main.render_command("ffmpeg",source,info,0,8,settings,scenes,comparison,compare=True))
            got = main.probe_media("ffprobe",comparison)
            self.assertEqual((got["width"],got["height"]),(1440,1280))
            self.assertTrue(got["audio"])
            self.assertAlmostEqual(got["duration"],8/1.20,delta=.35)

    def test_visual_profiles_and_comparison(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/"input.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i",
                              "testsrc2=s=320x180:r=12:d=3","-c:v","libx264",str(source)])
            info = main.probe_media("ffprobe",source)
            metrics = main.analyze_visual("ffmpeg",source,info,0,3)
            self.assertIn("block", metrics)
            self.assertIn("blur", metrics)
            self.assertIn("signalstats.YLOW", metrics)
            for profile in main.VISUAL_PROFILES:
                with self.subTest(profile=profile):
                    settings = main.Settings("original","720",False,False,False,15,
                                             "crop",visual=profile, intensity="Alta")
                    out = Path(folder)/"profile.mp4"
                    main.run_capture(main.render_command("ffmpeg",source,info,0,3,settings,[],out,metrics=metrics))
                    main.verify_output("ffprobe",out,info,settings,3/1.20)
            layered = main.Settings("original","720",False,False,False,15,
                                     "crop",visual="Profesional")
            layered_cmd = main.render_command("ffmpeg",source,info,0,3,layered,[],Path(folder)/"layered.mp4")
            layered_text=" ".join(layered_cmd)
            self.assertIn("gblur=sigma=1.15", layered_text)
            self.assertIn("blend=all_expr=", layered_text)
            compare_cmd = main.render_command("ffmpeg",source,info,0,3,layered,[],Path(folder)/"layered-compare.mp4",compare=True)
            compare_text=" ".join(compare_cmd)
            self.assertIn("hstack=inputs=2", compare_text)
            self.assertIn("blend=all_expr=", compare_text)
            settings = main.Settings("original","720",True,True,True,5,"crop",visual="Cinematográfico")
            out = Path(folder)/"compare.mp4"
            main.run_capture(main.render_command("ffmpeg",source,info,0,3,settings,[],out,compare=True))
            got = main.probe_media("ffprobe",out)
            self.assertEqual((got["width"],got["height"]),(640,180))
            self.assertAlmostEqual(got["duration"],3/1.20,delta=.35)

    def test_silence_detection_trim_and_av_sync(self):
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder)
            source=folder/"speech-gap.mp4"
            output=folder/"speech-gap-trimmed.mp4"
            main.run_capture([
                "ffmpeg","-v","error","-y",
                "-f","lavfi","-i","testsrc2=s=320x180:r=12:d=6",
                "-f","lavfi","-i",
                "aevalsrc=if(lt(t\\,2)+gte(t\\,4)\\,0.2*sin(2*PI*440*t)\\,0):s=48000:d=6",
                "-shortest","-c:v","libx264","-c:a","aac",str(source)
            ])
            info=main.probe_media("ffprobe",source)
            pauses=main.detect_audio_pauses("ffmpeg",source,info["duration"],noise_db=-32,min_silence=1.0)
            self.assertTrue(any(a>1.8 and b<4.2 for a,b in pauses),pauses)
            keep=main.build_keep_intervals(info["duration"],pauses,1.0,.25,.08)
            keep=main.align_intervals_to_frames(keep,info["fps"])
            self.assertLess(main.kept_duration(keep),info["duration"]-1.0)
            settings=main.Settings("original","720",False,False,False,5,"crop",
                                   silence_min=1.0,silence_keep=.25,silence_margin=.08)
            clip_pauses=[(max(0,a),min(info["duration"],b)) for a,b in pauses]
            command=main.render_command("ffmpeg",source,info,0,6,settings,[],output,
                                        audio_pauses=clip_pauses)
            main.run_capture(command)
            main.verify_output("ffprobe",output,info,settings,main.kept_duration(keep)/1.20)

    def test_real_demo_effects_in_export_and_repeat(self):
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder)
            source=folder/"source clip.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i",
                              "color=s=160x90:r=12:d=28","-f","lavfi","-i",
                              "sine=frequency=440:sample_rate=44100:duration=28",
                              "-c:v","libx264","-c:a","aac","-ac","2",str(source)])
            info=main.probe_media("ffprobe",source)
            settings=main.Settings("original","720",False,False,False,5,"crop",
                                   quality="Muy rápido",visual="Sin mejora",remove_silence=False)
            from dataclasses import replace
            def export(name, configuration, pauses=None):
                out=folder/name
                main.run_capture(main.render_command("ffmpeg",source,info,1,26,configuration,[],out,
                                                     audio_pauses=pauses))
                main.verify_output("ffprobe",out,info,configuration,(22 if pauses else 25)/1.20)
                return out
            def samples(path):
                pcm=subprocess.check_output(["ffmpeg","-v","error","-i",str(path),"-vn",
                                             "-ac","1","-ar","44100","-f","s16le","-"])
                return array.array("h",pcm)
            on=samples(export("on.mp4",settings))
            off=samples(export("off.mp4",replace(settings,sound_effects=False)))
            def difference(a,b):
                delta=[x-y for x,y in zip(on[int(a*44100):int(b*44100)],off[int(a*44100):int(b*44100)])]
                return math.sqrt(sum(v*v for v in delta)/len(delta))
            # Compare each exported sound to the actual lossless source, not
            # merely to another output (which could repeat the wrong sound).
            reference=samples(main.SFX_ASSET)
            for t in range(0,20):
                a,b=int(t*44100),int((t+.95)*44100)
                expected=reference[:b-a]
                actual=[x-y for x,y in zip(on[a:b],off[a:b])]
                power=sum(x*x for x in expected)
                gain=sum(x*y for x,y in zip(expected,actual))/power
                correlation=sum(x*y for x,y in zip(expected,actual))/math.sqrt(
                    power*sum(y*y for y in actual))
                self.assertGreater(correlation,.97,(t,correlation))
                self.assertAlmostEqual(gain,1.0,delta=.03,msg=str(t))
            self.assertGreater(max(abs(v) for v in on),max(abs(v) for v in off)*1.5)
            self.assertLess(max(abs(v) for v in on),32767)
            export("layered-normalized.mp4",replace(settings,visual="Profesional",normalize_audio=True))
            export("trimmed-normalized.mp4",replace(settings,remove_silence=True,silence_margin=0,
                   silence_keep=0,normalize_audio=True), [(5,8)])

    def test_multiple_cuts_all_audio_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/"source.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i",
                "testsrc2=s=160x90:r=24:d=12","-f","lavfi","-i",
                "sine=frequency=440:duration=12","-c:v","libx264","-c:a","aac",str(source)])
            info=main.probe_media("ffprobe",source)
            for normalize, sfx in ((False, False),(True,False),(False,True),(True,True)):
                with self.subTest(normalize=normalize,sfx=sfx):
                    config=main.Settings("original","720",False,False,False,1,"crop",
                        normalize_audio=normalize,sound_effects=sfx,
                        silence_margin=0,silence_keep=0,visual="Sin mejora")
                    out=Path(folder)/"output.mp4"
                    command=main.render_command("ffmpeg",source,info,0,12,config,[],out,
                                                audio_pauses=[(2,4),(6,8)])
                    main.run_capture(command)
                    main.verify_output("ffprobe",out,info,config,8/1.20)

    def test_kinetic_overlay_is_rendered_and_optional(self):
        info={"width":160,"height":90,"fps":"12","video_index":0,"audio":False}
        def frame(enabled):
            vf=main.make_video_filter(info,"vertical","720",False,False,False,1,"fit",0,5,[],
                                      color=False,like_heart=False,kinetic_lines=enabled)
            return subprocess.check_output(["ffmpeg","-v","error","-f","lavfi","-i",
                "color=black:s=160x90:r=12:d=5","-vf",vf+",select='gte(t,3.1)'",
                "-frames:v","1","-f","rawvideo","-pix_fmt","rgb24","-threads","1","-"])
        self.assertNotEqual(frame(True),frame(False))

    def test_silent_video(self):
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/"silent.mp4"
            output=Path(folder)/"out.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i","testsrc2=s=320x180:r=12:d=2","-c:v","libx264",str(source)])
            info=main.probe_media("ffprobe",source)
            self.assertFalse(info["audio"])
            self.assertEqual(main.analyze_signals("ffmpeg",source,info,True)[1],{})
            settings=main.Settings("vertical","720",False,False,False,15,"crop")
            main.run_capture(main.render_command("ffmpeg",source,info,0,2,settings,[],output))
            main.verify_output("ffprobe",output,info,settings,2/1.20)
            self.assertFalse(main.probe_media("ffprobe",output)["audio"])


if __name__=="__main__":
    unittest.main()


