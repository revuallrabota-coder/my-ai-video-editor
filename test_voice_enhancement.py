import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from voice_enhancement import enhance_source_voice

class NeuralVoiceTests(unittest.TestCase):
    def test_missing_model_does_not_silently_export(self):
        with patch.dict(os.environ,{"DEEP_FILTER_BIN":"/missing/deep-filter"}):
            with self.assertRaises(RuntimeError):
                enhance_source_voice(Path("unused.mp4"))

    @unittest.skipUnless(os.environ.get("DEEP_FILTER_BIN") and shutil.which("ffmpeg") and shutil.which("espeak-ng"),"real neural binary and speech fixture required")
    def test_real_neural_speech(self):
        from telegram_editor import duration_and_audio
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            dry=root/"speech.wav"
            source=root/"source.mp4"
            subprocess.run(["espeak-ng","-v","ru","-w",str(dry),"Проверяем чистоту речи и синхронизацию видео."],check=True)
            subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=black:s=180x320:r=30","-i",str(dry),"-f","lavfi","-i","anoisesrc=amplitude=0.02:sample_rate=48000","-filter_complex","[1:a]aresample=48000[s];[s][2:a]amix=duration=first:normalize=0[a]","-map","0:v","-map","[a]","-c:v","libx264","-c:a","aac","-shortest",str(source)],check=True,timeout=60)
            before=duration_and_audio(source)[0]
            enhance_source_voice(source)
            after,audio=duration_and_audio(source)
            self.assertTrue(audio)
            self.assertAlmostEqual(before,after,delta=.15)

if __name__=="__main__":unittest.main()
