import sys, types, unittest, tempfile, subprocess
from pathlib import Path
from unittest.mock import patch
from speech_review import review_text_cuts, explicit_phrase_cut, plan_speech_repeats, plain_transcript
from user_broll import plan_inserts, render_inserts
from telegram_editor import get_speech_keep_ranges, exclude_speech_repeats, Segment, duration_and_audio, base_video

class MontageTests(unittest.TestCase):
    def test_confirmed_deletion_and_pause(self):
        raw=[(.1,.4,"покажу"),(.5,.8,"нет"),(.9,1.1,"нет"),(11.,11.4,"цвет")]
        words,cuts=review_text_cuts(raw,"покажу цвет",14.)
        self.assertEqual(plain_transcript(words),"покажу цвет")
        self.assertEqual(len(cuts),1)
        kept=exclude_speech_repeats(get_speech_keep_ranges(words,14.,"tight"),cuts)
        self.assertLess(sum(x.end-x.start for x in kept),2.)
        self.assertTrue(all(s.end<=cuts[0][0] or s.start>=cuts[0][1] for s in kept))
    def test_no_fallback_for_mostly_silence(self):
        kept=get_speech_keep_ranges([(20.,20.3,"цвет"),(99.,99.4,"лак")],120.,"tight")
        self.assertLess(sum(x.end-x.start for x in kept),2.)
    def test_many_pauses_no_full_video_fallback(self):
        words=[(i*1.0+.1,i*1.0+.3,"слово") for i in range(100)]
        kept=get_speech_keep_ranges(words,100.,"tight")
        self.assertGreater(len(kept),85)
        self.assertLess(sum(x.end-x.start for x in kept),60.)
    def test_fix_is_not_cut(self):
        w,c=review_text_cuts([(0,.4,"гелак"),(.5,1.,"цвет")],"гель-лак цвет",1.)
        self.assertEqual(c,[])
    def test_explicit_cut(self):
        w,c=explicit_phrase_cut([(0,.4,"цвет"),(.5,.8,"нет"),(.9,1.2,"нет"),(3.,3.4,"покажу")],"нет нет")
        self.assertEqual(plain_transcript(w),"цвет покажу")
        self.assertLessEqual(c[0],.5)
        self.assertGreaterEqual(c[1],1.2)
    def test_anchor_order(self):
        w=[(1,1.3,"покажу"),(1.4,1.7,"вблизи"),(6,6.5,"цвет")]
        slots,missing=plan_inserts([(Path("a"),"вблизи",2.5,0),(Path("b"),"вблизи",2,0),(Path("c"),"нет",2,0)],w,10)
        self.assertEqual(len(slots),2)
        self.assertGreaterEqual(slots[1][0],slots[0][1])
        self.assertEqual(missing,["нет"])
    def test_real_ffmpeg_cutaway_keeps_audio_and_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); base=root/"base.mp4"; clip=root/"clip.mp4"; out=root/"out.mp4"
            subprocess.run(["ffmpeg","-loglevel","error","-y","-f","lavfi","-i","color=red:s=360x640:r=30:d=4","-f","lavfi","-i","sine=frequency=440:duration=4","-c:v","libx264","-threads","2","-c:a","aac","-shortest",str(base)],check=True)
            subprocess.run(["ffmpeg","-loglevel","error","-y","-f","lavfi","-i","color=blue:s=360x640:r=30:d=3","-c:v","libx264","-threads","2",str(clip)],check=True)
            normalized=root/"norm.mp4"
            base_video(base,normalized,[Segment(0,4)],True,audio_profile="off",quality="balanced")
            result,count,missing=render_inserts(normalized,out,[(clip,"цвет",2,0)],[(1,1.3,"цвет")],"balanced")
            self.assertEqual(count,1)
            self.assertEqual(missing,[])
            seconds,audio=duration_and_audio(result)
            self.assertTrue(audio)
            self.assertAlmostEqual(seconds,4,delta=.2)
            def pixel(t):
                return subprocess.check_output(["ffmpeg","-loglevel","error","-ss",str(t),"-i",str(result),"-frames:v","1","-vf","scale=1:1","-f","rawvideo","-pix_fmt","rgb24","-"])
            self.assertGreater(pixel(.3)[0],pixel(.3)[2])
            self.assertGreater(pixel(1.8)[2],pixel(1.8)[0])
            self.assertGreater(pixel(3.5)[0],pixel(3.5)[2])

if __name__=="__main__":unittest.main()
