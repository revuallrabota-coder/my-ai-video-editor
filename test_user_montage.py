import sys, types, unittest, tempfile, subprocess
from pathlib import Path
from unittest.mock import patch
from speech_review import review_plain_text, review_text_cuts, explicit_phrase_cut, plan_speech_repeats, plain_transcript
from user_broll import plan_inserts, render_inserts
from telegram_editor import get_speech_keep_ranges, exclude_speech_repeats, Segment, duration_and_audio, base_video

class MontageTests(unittest.TestCase):
    def test_sparse_caption_sounds(self):
        from reels_effects import pick_caption_cues
        words=[(float(i),i+.2,"важный" if i%4==0 else "обычный") for i in range(64)]
        cues=pick_caption_cues(words,64)
        self.assertLessEqual(len(cues),3)
        self.assertEqual(len({kind for _,kind in cues}),len(cues))
        self.assertTrue(all(b[0]-a[0]>=12 for a,b in zip(cues,cues[1:])))
    def test_sound_revision_parser(self):
        from revision_session import parse_sound_revision
        words=[(3.,3.4,"важная"),(3.5,4.,"фраза")]
        self.assertEqual(parse_sound_revision("Убери все звуки",words,10),(0.,10,0.))
        self.assertEqual(parse_sound_revision("Убери звук с 2 по 4 секунду",words,10),(2.,4.,0.))
        self.assertEqual(parse_sound_revision("Сделай эффекты тише",words,10),(0.,10,.35))
        self.assertEqual(parse_sound_revision("Убери звук на словах «важная фраза»",words,10),(2.8,4.5,0.))

    def test_voice_cleanup_reduces_noise_relative_to_signal(self):
        import numpy as np
        from telegram_editor import audio_filterchain
        sr=48000
        t=np.arange(sr*6)/sr
        noise=np.random.default_rng(42).normal(0,.012,t.shape)+.025*np.sin(2*np.pi*50*t)
        speech=(.11*np.sin(2*np.pi*440*t)+.04*np.sin(2*np.pi*1800*t))*((t>=2)&(t<4))
        raw=(noise+speech).astype("<f4")
        def ratio(x):
            rms=lambda a,b:np.sqrt(np.mean(x[int(a*sr):int(b*sr)]**2))
            return 20*np.log10(rms(2.5,3.5)/rms(.8,1.8))
        for profile in ("balanced","strong"):
            out=subprocess.run(["ffmpeg","-v","error","-f","f32le","-ar",str(sr),"-ac","1","-i","pipe:0",
                "-af",audio_filterchain(profile),"-f","f32le","-ar",str(sr),"-ac","1","pipe:1"],
                input=raw.tobytes(),capture_output=True,check=True)
            cleaned=np.frombuffer(out.stdout,dtype="<f4")
            self.assertLess(abs(len(cleaned)-len(raw)),sr*.05)
            self.assertGreater(ratio(cleaned),ratio(raw)+1)
            self.assertLessEqual(np.max(np.abs(cleaned)),.86)
        self.assertEqual(audio_filterchain("off"),"")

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
    def test_plain_text_single_word_deletion(self):
        raw=[(.1,.4,"Я"),(.5,.8,"сейчас"),(.9,1.2,"покажу"),(1.3,1.6,"цвет")]
        words,cuts=review_plain_text(raw,"Я покажу цвет",2.)
        self.assertEqual(plain_transcript(words),"Я покажу цвет")
        self.assertEqual(len(cuts),1)
        self.assertLessEqual(cuts[0][0],.5)
        self.assertGreaterEqual(cuts[0][1],.8)
    def test_plain_text_mixed_fix_and_delete(self):
        raw=[(.1,.4,"покажу"),(.5,.8,"лишнее"),(.9,1.2,"гелак"),(1.3,1.6,"цвет")]
        words,cuts=review_plain_text(raw,"покажу гель-лак цвет",2.)
        self.assertEqual(plain_transcript(words),"покажу гель-лак цвет")
        self.assertEqual(words[1][:2],(.9,1.2))
        self.assertEqual(len(cuts),1)
        self.assertGreaterEqual(cuts[0][1],.8)
    def test_mixed_rewrite_does_not_block_confirmed_deletion(self):
        raw=[(.1,.4,"Девочки"),(.5,.8,"просто"),(.9,1.2,"буквально"),(1.3,1.6,"золото"),(1.7,2.,"нет"),(2.1,2.4,"нет"),(2.5,2.8,"покажу"),(2.9,3.2,"вблизи")]
        warnings=[]
        words,cuts=review_plain_text(raw,"Девочки настоящее золото покажу вблизи .",4.,warnings=warnings)
        self.assertEqual(plain_transcript(words),"Девочки настоящее золото покажу вблизи.")
        self.assertTrue(warnings)
        self.assertTrue(any(a<=1.7 and b>=2.4 for a,b in cuts))
        self.assertFalse(any(a<1.2 and b>.5 for a,b in cuts))
    def test_plain_punctuation_and_yo(self):
        raw=[(.1,.4,"всё"),(.5,.8,"лишнее"),(.9,1.2,"верно")]
        words,cuts=review_plain_text(raw,"все верно .",2.)
        self.assertEqual(plain_transcript(words),"все верно.")
        self.assertEqual(len(cuts),1)

    def test_plain_text_reject_unrelated_message(self):
        with self.assertRaises(ValueError):
            review_plain_text([(0,.4,"цвет")],"привет",1.)
    def test_chat_accepts_plain_edited_text(self):
        import process_uploaded_video as p
        raw=[(.1,.4,"покажу"),(.5,.8,"лишнее"),(.9,1.2,"цвет")]
        updates=[{"update_id":9,"message":{"message_id":5,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":"Текст и нарезка"}},{"update_id":10,"message":{"message_id":6,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":"покажу цвет"}}]
        updates.append({"update_id":11,"message":{"message_id":6,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":"Готово"}})
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},updates]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,2.,0.)
        self.assertEqual(plain_transcript(words),"покажу цвет")
        self.assertEqual(len(cuts),1)

    def test_last_corrected_transcript_is_used(self):
        import process_uploaded_video as p
        raw=[(.1,.4,"гель"),(.5,.8,"лак"),(.9,1.2,"цвет")]
        def upd(i,text,kind="message"):
            return {"update_id":i,kind:{"message_id":i,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":text}}
        updates=[upd(10,"гель лак свет"),upd(11,"гель лак оттенок","edited_message"),upd(12,"Готово")]
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},updates]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,2.,0.)
        self.assertEqual(plain_transcript(words),"гель лак оттенок")
    def test_rejected_edit_cannot_launch_old_transcript(self):
        import process_uploaded_video as p
        raw=[(.1,.4,"гель"),(.5,.8,"лишнее"),(.9,1.2,"цвет")]
        def upd(i,text):
            return {"update_id":i,"message":{"message_id":i,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":text}}
        updates=[upd(9,"Текст и нарезка"),upd(10,"совсем посторонний"),upd(11,"Готово"),upd(12,"гель цвет"),upd(13,"Готово")]
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},updates]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,2.,0.)
        self.assertEqual(plain_transcript(words),"гель цвет")
        self.assertEqual(len(cuts),1)
    def test_ambiguous_shortening_must_not_keep_hidden_speech(self):
        from speech_review import review_confirmed_edit
        raw=[(.1,.4,"Девочки"),(.5,.8,"просто"),(.9,1.2,"буквально"),(1.3,1.6,"золото")]
        with self.assertRaises(ValueError):
            review_confirmed_edit(raw,"Девочки настоящее золото",2.)
    def test_subtitles_only_accepts_full_rewrite_without_cuts(self):
        from speech_review import replace_subtitles_only
        raw=[(.1,.4,"что"),(.5,.8,"-то"),(.9,1.2,"неверно")]
        words,cuts=replace_subtitles_only(raw,"что-то правильно",2.)
        self.assertEqual(plain_transcript(words),"что-то правильно")
        self.assertEqual(cuts,[])
    def test_chat_subtitles_only_after_rejection(self):
        import process_uploaded_video as p
        raw=[(.1,.4,"что"),(.5,.8,"-то"),(.9,1.2,"неверно")]
        def upd(i,text):
            return {"update_id":i,"message":{"message_id":i,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":text}}
        updates=[upd(10,"что-то правильно"),upd(11,"Только субтитры"),upd(12,"что-то правильно"),upd(13,"Готово")]
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},updates]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,2.,0.)
        self.assertEqual(plain_transcript(words),"что-то правильно")
        self.assertEqual(cuts,[])
    def test_short_reply_does_not_replace_entire_transcript(self):
        import process_uploaded_video as p
        original="Мастера сами придумали идеал маникюра которому сейчас все пытаются соответствовать это значит что нужно работать"
        raw=[(float(i),i+.5,w) for i,w in enumerate(original.split())]
        corrected=original.replace("маникюра","покрытия")
        def upd(i,text):
            return {"update_id":i,"message":{"message_id":i,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":text}}
        updates=[upd(10,"Это значит"),upd(11,"Готово"),upd(12,corrected),upd(13,"Готово")]
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},updates]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,20.,0.)
        self.assertEqual(plain_transcript(words),corrected)
        self.assertEqual(cuts,[])
    def test_default_captions_only_does_not_cut(self):
        import process_uploaded_video as p
        raw=[(.1,.4,"что"),(.5,.8,"-то"),(.9,1.2,"неверно")]
        def upd(i,text):
            return {"update_id":i,"message":{"message_id":i,"from":{"id":123},"chat":{"id":123,"type":"private"},"text":text}}
        with patch.object(p,"send_text"),patch.object(p,"call_api",side_effect=[[],{"message_id":4},[upd(10,"что-то правильно"),upd(11,"Готово")]]):
            words,delay,cuts=p.wait_for_transcript_review("fake",123,raw,2.,0.)
        self.assertEqual(plain_transcript(words),"что-то правильно")
        self.assertEqual(cuts,[])
    def test_caption_correction_preserves_original_ranges(self):
        from speech_review import correct_caption_text
        raw=[(.1,.4,"гельлак"),(.5,.8,"цвет")]
        fixed=correct_caption_text(raw,"гель лак оттенок")
        self.assertEqual(plain_transcript(fixed),"гель лак оттенок")
        self.assertAlmostEqual(fixed[0][0],.1)
        self.assertAlmostEqual(fixed[-1][1],.8)
        self.assertEqual(plain_transcript(raw),"гельлак цвет")
    def test_explicit_cut(self):
        w,c=explicit_phrase_cut([(0,.4,"цвет"),(.5,.8,"нет"),(.9,1.2,"нет"),(3.,3.4,"покажу")],"нет нет")
        self.assertEqual(plain_transcript(w),"цвет покажу")
        self.assertLessEqual(c[0],.5)
        self.assertGreaterEqual(c[1],1.2)
    def test_poll_retries_same_offset(self):
        import bot_api_editor as bot
        import requests
        good=types.SimpleNamespace(ok=True,json=lambda:{"ok":True,"result":[]})
        with patch.object(bot.requests,"post",side_effect=[requests.Timeout(),good]) as post, patch.object(bot.time,"sleep"):
            self.assertEqual(bot.call_api("fake","getUpdates",{"offset":42}),[])
            self.assertEqual(post.call_count,2)
            self.assertEqual(post.call_args_list[0].kwargs["data"],post.call_args_list[1].kwargs["data"])
    def test_natural_direction(self):
        from montage_instructions import parse_direction
        self.assertEqual(parse_direction("Второе видео вставь, когда я говорю про цвет, покажи как открываю гель-лак"),(2,"insert","цвет",2.5,0.,"open_bottle"))
        self.assertEqual(parse_direction("Третье видео — продолжение речи")[1],"main")
    def test_recover_speech_source(self):
        from revision_session import recover_speech_source
        a,b=map(Path,["a","b"])
        with patch("revision_session.keyboard",return_value={"message_id":1}), patch("revision_session.messages",return_value=iter(["Речь 2"])), patch("revision_session.call_api"):
            self.assertEqual(recover_speech_source("fake",123,[a,b],{a}),b)
    def test_move_spoken_hook(self):
        from speech_review import move_phrase_bounds,move_ranges_first,map_words_to_ranges
        words=[(.3,.7,"Привет"),(3.,3.5,"тонкие"),(3.5,4.,"ногти"),(5.,5.4,"дальше")]
        bounds=move_phrase_bounds(words,"тонкие ногти")
        ranges=move_ranges_first([Segment(0,6)],bounds)
        self.assertAlmostEqual(sum(r.end-r.start for r in ranges),6)
        mapped=map_words_to_ranges(words,ranges)
        self.assertEqual([w[2] for w in mapped],["тонкие","ногти","Привет","дальше"])
        self.assertLess(mapped[0][0],.1)
        with self.assertRaises(ValueError):move_phrase_bounds(words,"несуществующая фраза")
    def test_real_ffmpeg_moved_hook(self):
        from speech_review import move_ranges_first
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/"source.mp4"; out=root/"out.mp4"
            subprocess.run(["ffmpeg","-loglevel","error","-y","-f","lavfi","-i","color=red:s=180x320:r=30:d=2",
                            "-f","lavfi","-i","color=blue:s=180x320:r=30:d=2","-f","lavfi","-i","sine=frequency=440:duration=2",
                            "-f","lavfi","-i","sine=frequency=880:duration=2","-filter_complex",
                            "[0:v][2:a][1:v][3:a]concat=n=2:v=1:a=1[v][a]","-map","[v]","-map","[a]",
                            "-c:v","libx264","-threads","2","-c:a","aac",str(source)],check=True)
            ranges=move_ranges_first([Segment(0,4)],(2.,4.))
            base_video(source,out,ranges,True,audio_profile="off",quality="balanced")
            duration,audio=duration_and_audio(out)
            self.assertTrue(audio)
            self.assertAlmostEqual(duration,4,delta=.25)
            def pixel(t):
                return subprocess.check_output(["ffmpeg","-loglevel","error","-ss",str(t),"-i",str(out),"-frames:v","1","-vf","scale=1:1","-f","rawvideo","-pix_fmt","rgb24","-"])
            self.assertGreater(pixel(.5)[2],pixel(.5)[0])
            self.assertGreater(pixel(2.7)[0],pixel(2.7)[2])
            import numpy as np
            for t,expected in ((.5,880),(2.7,440)):
                raw=subprocess.check_output(["ffmpeg","-loglevel","error","-ss",str(t),"-i",str(out),"-t","0.4","-vn","-ac","1","-ar","8000","-f","s16le","-"])
                samples=np.frombuffer(raw,dtype="<i2")
                freq=np.fft.rfftfreq(len(samples),1/8000)[np.argmax(np.abs(np.fft.rfft(samples)))]
                self.assertAlmostEqual(freq,expected,delta=15)
    def test_actual_chat_intake_multiple_clips(self):
        from revision_session import collect_local_roles
        a,b,c=map(Path,["a","b","c"])
        messages=["Настроить монтаж видео 2","Нарежь несколько вставок с цветами гель-лаков",
                  "Настроить монтаж видео 3","Ориентир открытие флаконы","Начать монтаж"]
        with patch("revision_session.keyboard",return_value={"message_id":1}) as keyboard, patch("revision_session.messages",return_value=iter(messages)), patch("revision_session.call_api"), patch("revision_session.send_text"):
            mains,inserts=collect_local_roles("fake",123,[a,b,c])
        self.assertEqual(mains,[a])
        self.assertEqual([x[0] for x in inserts],[b,c])
        self.assertEqual(inserts[0][5],3)
        self.assertEqual(inserts[1][4],"open_bottle")
        self.assertIn(["Настроить монтаж видео 3"],keyboard.call_args.args[-1])
    def test_speech_recognition_retries_without_vad(self):
        import wave
        import struct
        from telegram_editor import transcribe_words
        calls=[]
        token=types.SimpleNamespace(word="цвет",start=.1,end=.5)
        segment=types.SimpleNamespace(words=[token],text="цвет",start=.1,end=.5,no_speech_prob=.1,avg_logprob=-.2)
        def recognize(path,**kwargs):
            calls.append(kwargs["vad_filter"])
            return (iter([] if kwargs["vad_filter"] else [segment]),None)
        module=types.SimpleNamespace(WhisperModel=lambda *a,**k:types.SimpleNamespace(transcribe=recognize))
        def wav_file(args):
            with wave.open(str(args[-1]),"wb") as out:
                out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000)
                out.writeframes(struct.pack("<h",300)*16000)
        with patch.dict(sys.modules,{"faster_whisper":module}), patch("telegram_editor.duration_and_audio",return_value=(1.,True)), patch("telegram_editor.execute",side_effect=wav_file):
            result=transcribe_words(Path("fake.mov"))
        self.assertEqual(calls,[True,True,False])
        self.assertEqual(result,[(.1,.5,"цвет")])
    def test_actual_revision_dispatch(self):
        from revision_session import audio_revision_session
        import json
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            original=folder/"original.mp4"
            original.write_bytes(b"x"*1200)
            (folder/"voice.wav").write_bytes(b"x")
            (folder/"words.json").write_text(json.dumps([[0,1,"цвет"]]))
            sources=[Path("a"),Path("b")]
            def render(destination,plan,revision_folder):
                self.assertEqual(plan,[])
                destination.write_bytes(b"x"*1200)
                (revision_folder/"voice.wav").write_bytes(b"x")
                return {"user_insert_count":0}
            with patch("revision_session.keyboard",return_value={"message_id":1}), patch("revision_session.messages",return_value=iter(["Убери вставку","Всё готово"])), patch("revision_session.send_text"), patch("revision_session.call_api"), patch("telegram_editor.duration_and_audio",return_value=(5.,True)), patch("telegram_delivery.telegram_copy",side_effect=lambda src,dst:src), patch("telegram_delivery.send_video_to_telegram") as send:
                audio_revision_session("fake",123,original,folder,render_version=render,source_clips=sources,inserts=[(sources[1],"авто",2.5,0,None)])
                send.assert_called_once()
    def test_last_caption_revision_survives_next_render(self):
        from revision_session import audio_revision_session
        import json
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            original=folder/"original.mp4"
            original.write_bytes(b"x"*1200)
            (folder/"voice.wav").write_bytes(b"x")
            raw=[(0.,.4,"гель"),(.5,1.,"лак"),(1.1,1.4,"лишняя"),(1.5,1.8,"фраза"),(2.,2.4,"цвет")]
            (folder/"words.json").write_text(json.dumps(raw))
            sources=[Path("a"),Path("b")]
            rendered=[]
            def render(destination,plan,revision_folder,*,revised_words=None,intro_bounds=None,revised_cuts=()):
                rendered.append((plain_transcript(revised_words),list(revised_cuts)))
                destination.write_bytes(b"x"*1200)
                (revision_folder/"voice.wav").write_bytes(b"x")
                return {"user_insert_count":len(plan)}
            requests=["Вырезать речь","гель лак цвет","гель лак цвет.","Применить текст","Убери вставку","Всё готово"]
            with patch("revision_session.keyboard",return_value={"message_id":1}), patch("revision_session.messages",return_value=iter(requests)), patch("revision_session.send_text"), patch("revision_session.call_api"), patch("telegram_editor.duration_and_audio",return_value=(5.,True)), patch("telegram_delivery.telegram_copy",side_effect=lambda src,dst:src), patch("telegram_delivery.send_video_to_telegram") as send:
                audio_revision_session("fake",123,original,folder,render_version=render,source_clips=sources,inserts=[(sources[1],"авто",2.5,0,None)],original_words=raw)
                self.assertEqual([r[0] for r in rendered],["гель лак цвет.","гель лак цвет."])
                self.assertEqual(rendered[0][1],rendered[1][1])
                self.assertTrue(any(a<=1.1 and b>=1.8 for a,b in rendered[0][1]))
                self.assertEqual(send.call_count,2)
    def test_restore_speech_and_undo(self):
        from revision_session import audio_revision_session
        import json
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)
            original=folder/"original.mp4"
            original.write_bytes(b"x"*1200)
            (folder/"voice.wav").write_bytes(b"x")
            full=[(0.,.4,"это"),(.5,1.,"значит"),(1.1,1.4,"важная"),(1.5,1.8,"речь")]
            short=full[:2]
            (folder/"words.json").write_text(json.dumps(short))
            rendered=[]
            delivered=[]
            def render(destination,plan,revision_folder,*,revised_words=None,intro_bounds=None,revised_cuts=()):
                rendered.append((plain_transcript(revised_words),list(revised_cuts)))
                destination.write_bytes(b"x"*1200)
                (revision_folder/"voice.wav").write_bytes(b"x")
                return {"user_insert_count":0}
            def send(token,owner,path,caption):delivered.append(path)
            requests=["Восстановить речь","Отменить правку","Всё готово"]
            with patch("revision_session.keyboard",return_value={"message_id":1}), patch("revision_session.messages",return_value=iter(requests)), patch("revision_session.send_text"), patch("revision_session.call_api"), patch("telegram_editor.duration_and_audio",return_value=(5.,True)), patch("telegram_delivery.telegram_copy",side_effect=lambda src,dst:src), patch("telegram_delivery.send_video_to_telegram",side_effect=send):
                audio_revision_session("fake",123,original,folder,render_version=render,original_words=short,full_speech_words=full,initial_cuts=[(1.1,1.8)])
            self.assertEqual(rendered,[("это значит важная речь",[])])
            self.assertEqual(len(delivered),2)
            self.assertEqual(delivered[-1],original)
    def test_spoken_clip_and_count(self):
        from montage_instructions import clip_number,requested_insert_count
        self.assertEqual(clip_number("Вставка три вблизи"),3)
        self.assertEqual(requested_insert_count("Сделай несколько вставок по 2–3 секунды"),3)
    def test_revision_replaces_selected_cutaways(self):
        from montage_instructions import revision_insert_plan
        a,b,c=map(Path,["a","b","c"])
        old=[(b,"авто",2.5,0,None),(c,"авто",2.5,0,None)]
        self.assertEqual(revision_insert_plan("Убери вставку", [a,b,c],old),[])
        plan=revision_insert_plan("Убери вставку из второго и третьего видео, сделай несколько вставок с цветами гель-лаков",[a,b,c],old)
        self.assertEqual([x[0] for x in plan],[b,c])
        self.assertEqual(sum(x[5] for x in plan),3)
        self.assertTrue(all(x[4]=="colors" for x in plan))
    def test_auto_insert(self):
        slots,missing=plan_inserts([(Path("a"),"авто",2.5,0)],[(1,1.4,"покажу"),(2,2.4,"вблизи")],8)
        self.assertEqual(slots[0][0],2)
        self.assertFalse(missing)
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
