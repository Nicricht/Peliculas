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
        self.assertEqual(times[0],6)
        self.assertTrue(all(b-a>=11 for a,b in zip(times,times[1:])))


class SoundEffectTests(unittest.TestCase):
    def test_ten_boosted_cinematic_effects_repeat_every_two_seconds(self):
        expression=main.build_sound_effect_expression(240)
        self.assertIn("mod(t-2.000,20)",expression)
        self.assertIn("mod(t-20.000,20)",expression)
        self.assertEqual(expression.count("between("), 10)
        self.assertIn("0.24*(sin(2*PI*46*", expression)
        self.assertIn("0.17*(sin(2*PI*38*", expression)
        self.assertNotIn("mod(t-14.000,24)", expression)
        self.assertNotIn("mod(t-18.000,24)", expression)
        self.assertLess(len(expression), 6000)
        self.assertNotIn("PI*46*x", expression)
        self.assertNotIn("PI*110*x", expression)
        self.assertIn("mod(t-2.000,20)", expression)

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
            manifest.write_text(__import__("json").dumps(main.export_session_data(video,plan,settings)),encoding="utf-8")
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
                __import__("json").dumps(main.export_session_data(video,plan,original)),encoding="utf-8")
            self.assertFalse(main.matching_export_session(video,output,plan,changed))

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
        self.assertIn("[acat]",command)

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
                    main.verify_output("ffprobe",output,info,settings,12)
            settings = main.Settings("vertical","720",False,True,True,5,"crop",
                                     visual="Cinematográfico",normalize_audio=True)
            comparison = folder/"compare-effects.mp4"
            main.run_capture(main.render_command("ffmpeg",source,info,0,8,settings,scenes,comparison,compare=True))
            got = main.probe_media("ffprobe",comparison)
            self.assertEqual((got["width"],got["height"]),(1440,1280))
            self.assertTrue(got["audio"])
            self.assertAlmostEqual(got["duration"],8,delta=.35)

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
                    main.verify_output("ffprobe",out,info,settings,3)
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
            self.assertAlmostEqual(got["duration"],3,delta=.35)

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
            main.verify_output("ffprobe",output,info,settings,main.kept_duration(keep))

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
            main.verify_output("ffprobe",output,info,settings,2)
            self.assertFalse(main.probe_media("ffprobe",output)["audio"])


if __name__=="__main__":
    unittest.main()
