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
                    settings=main.Settings(fmt,"720",True,zoom,glitch,5,mode,False)
                    output=folder/f"{fmt}-{mode}.mp4"
                    anchors=[(0,.2),(6,.8)] if mode=="smart" else None
                    main.run_capture(main.render_command("ffmpeg",source,info,0,12,settings,scenes,output,anchors))
                    main.verify_output("ffprobe",output,info,settings,12)

    def test_silent_video(self):
        with tempfile.TemporaryDirectory() as folder:
            source=Path(folder)/"silent.mp4"
            output=Path(folder)/"out.mp4"
            main.run_capture(["ffmpeg","-v","error","-y","-f","lavfi","-i","testsrc2=s=320x180:r=12:d=2","-c:v","libx264",str(source)])
            info=main.probe_media("ffprobe",source)
            self.assertFalse(info["audio"])
            self.assertEqual(main.analyze_signals("ffmpeg",source,info,True)[1],{})
            settings=main.Settings("vertical","720",False,False,False,15,"crop",False)
            main.run_capture(main.render_command("ffmpeg",source,info,0,2,settings,[],output))
            main.verify_output("ffprobe",output,info,settings,2)
            self.assertFalse(main.probe_media("ffprobe",output)["audio"])


if __name__=="__main__":
    unittest.main()
