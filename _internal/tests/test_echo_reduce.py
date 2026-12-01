"""DSP and job-level regression tests: synthetic signals only, no speech model."""
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import wave

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from parallel_audio import ParallelPlan, Track, Utterance, execute_parallel
from echo_review import duplicate_candidates, render_review

HAS_NUMPY=importlib.util.find_spec('numpy') is not None
if HAS_NUMPY:
    import numpy as np
    from engines import echo_reduce as dsp

class EchoPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.source=self.root/'sample.m4a'
        self.source.write_bytes(b'original')
        self.tracks=(Track(self.source,'PC',0,0,0,True),Track(self.source,'本人',0,0,1,False))
        self.plan=ParallelPlan(self.root,self.root/'out',self.tracks,source_file=self.source,
            echo_reference=(0,0),echo_target=(0,1),echo_reduce=True,check_duplicates=True)

    def test_pair_requires_distinct_selected_channels_and_fixed_target(self):
        self.plan.validate()
        for plan in (replace(self.plan,echo_reference=(0,1)),
                     replace(self.plan,echo_target=(0,3)),
                     replace(self.plan,tracks=(self.tracks[0],replace(self.tracks[1],diarize=True))),
                     replace(self.plan,tracks=(self.tracks[0],replace(self.tracks[1],offset_ms=1))),
                     replace(self.plan,transcript=False,mix=True)):
            with self.assertRaises(ValueError):
                plan.validate()

    def test_save_processed_audio_review_and_preserve_full_merge(self):
        seen=[]
        def prepare(reference,target,path):
            self.assertEqual(reference,self.tracks[0])
            self.assertEqual(target,self.tracks[1])
            path.write_bytes(b'processed fixture')
            return {'applied_blocks':2,'blocks':3}
        def transcribe(track,path,index,total):
            seen.append(index)
            path.write_text('[00:00:01.500] SPEAKER_00: 本日の会議を始めます。\n',encoding='utf-8')
        result=execute_parallel(self.plan,prepare_echo=prepare,transcribe=transcribe)
        self.assertEqual(result.status,'完了')
        self.assertEqual(seen,[0,1])
        self.assertEqual(len(result.rows),2)
        self.assertTrue((result.folder/'echo_reduced_sample.wav').exists())
        review=(result.folder/'echo_review_sample.csv').read_text(encoding='utf-8-sig')
        self.assertIn('本日の会議を始めます',review)
        self.assertIn('削除していません',review)
        manifest=json.loads((result.folder/'tracks_sample.json').read_text())
        self.assertEqual(manifest['echo']['candidates'],1)
        self.assertEqual(manifest['echo']['reduction_status'],'complete')
        self.assertEqual(self.source.read_bytes(),b'original')

    def test_failed_preprocessing_does_not_recognize_raw_microphone(self):
        seen=[]
        def prepare(*args):
            raise RuntimeError('synthetic failure')
        def transcribe(track,path,index,total):
            seen.append(index)
            path.write_text('[00:00:00.000] SPEAKER_00: test\n',encoding='utf-8')
        result=execute_parallel(self.plan,prepare_echo=prepare,transcribe=transcribe)
        self.assertEqual(seen,[0])
        self.assertEqual(result.status,'一部完了')
        self.assertTrue((result.folder/'merged_partial_sample.txt').exists())
        manifest=json.loads((result.folder/'tracks_sample.json').read_text())
        self.assertEqual(manifest['echo']['review_status'],'unavailable')
        self.assertEqual(manifest['tracks'][1]['status'],'failed')

    def test_review_finds_split_reference_but_not_short_or_distant_matches(self):
        def row(t,s,text,track,sequence):
            return Utterance(t,s,text,'sample',track,sequence)
        rows=[row(1000,'PC','本日の会議を',0,0),row(2000,'PC','始めますのでよろしくお願いします',0,1),
              row(2500,'本人','本日の会議を始めますので',1,0),
              row(2600,'本人','はい',1,1),row(3000,'本人','私の資料を共有します',1,2),
              row(100000,'本人','本日の会議を始めますので',1,3)]
        result=duplicate_candidates(rows,0,1)
        self.assertEqual(len(result),1)
        self.assertEqual(result[0][0].sequence,0)
        self.assertIn('削除していません',render_review(result))
        self.assertEqual(len(rows),6)

    def test_dependency_present_on_dedicated_ci(self):
        if os.environ.get('REQUIRE_ECHO_NUMPY')=='1':
            self.assertTrue(HAS_NUMPY,'NumPy required for DSP tests')

@unittest.skipUnless(HAS_NUMPY,'NumPy absent in bare application test runtime')
class RealEchoTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.rng=np.random.default_rng(42)
    def wav(self,name,x):
        path=self.root/name
        with wave.open(str(path),'wb') as w:
            w.setparams((1,2,48000,0,'NONE','not compressed'))
            w.writeframes(np.clip(np.rint(x*32768),-32768,32767).astype('<i2').tobytes())
        return path
    def test_delay_reflection_and_independent_near_voice(self):
        n=dsp.BLOCK
        ref=self.rng.normal(0,.07,n+2*dsp.MAX_DELAY)
        near=self.rng.normal(0,.025,n)
        for delay in (1680,2880):
            x=ref[dsp.MAX_DELAY-delay:dsp.MAX_DELAY-delay+n]
            reflection=ref[dsp.MAX_DELAY-delay-960:dsp.MAX_DELAY-delay-960+n]
            mic=.65*x+.3*reflection+near
            reduced,lag,corr,used=dsp.reduce_block(ref,mic)
            self.assertTrue(used)
            self.assertLessEqual(abs(lag-delay),6)
            self.assertLess(np.mean((reduced-near)**2),np.mean((mic-near)**2)*.20)
            self.assertAlmostEqual(float(reduced@near/(near@near)),1.,delta=.08)
        reduced,_,_,used=dsp.reduce_block(ref,near)
        self.assertFalse(used)
        np.testing.assert_array_equal(reduced,near)

    def test_silent_reference_is_bit_exact_and_duration_is_preserved(self):
        n=dsp.BLOCK+123
        reference=self.wav('ref.wav',np.zeros(n))
        target=self.wav('mic.wav',self.rng.normal(0,.03,n))
        before=target.read_bytes()
        dest=self.root/'clean.wav'
        stats=dsp.reduce_wav(reference,target,dest)
        self.assertEqual(stats['frames'],n)
        self.assertEqual(stats['applied_blocks'],0)
        self.assertEqual(target.read_bytes(),before)
        with wave.open(str(target),'rb') as a, wave.open(str(dest),'rb') as b:
            self.assertEqual(a.getnframes(),b.getnframes())
            self.assertEqual(a.readframes(n),b.readframes(n))

    def test_real_worker_passes_cleaned_wav_only_to_selected_mic(self):
        import shutil
        import queue
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from core import Config
        from parallel_job import parallel_worker
        from process_control import ProcessRegistry, kill_owned_process

        ffmpeg=shutil.which('ffmpeg')
        ffprobe=shutil.which('ffprobe')
        if not ffmpeg or not ffprobe:
            if os.environ.get('CHANNEL_REQUIRE_FFMPEG')=='1':
                self.fail('FFmpeg/FFprobe required for integration')
            self.skipTest('FFmpeg/FFprobe absent')
        n=dsp.BLOCK
        reference=self.rng.normal(0,.07,n)
        mic=np.r_[np.zeros(1920),reference[:-1920]]*.8+self.rng.normal(0,.025,n)
        source=self.root/'meeting.wav'
        with wave.open(str(source),'wb') as out:
            out.setparams((2,2,48000,0,'NONE','not compressed'))
            out.writeframes(np.clip(np.rint(np.column_stack((reference,mic))*32768),
                                    -32768,32767).astype('<i2').tobytes())
        before=source.read_bytes()
        tracks=(Track(source,'PC',0,0,0,True),Track(source,'本人',0,0,1,False))
        plan=ParallelPlan(self.root,self.root/'out',tracks,source_file=source,
            echo_reference=(0,0),echo_target=(0,1),echo_reduce=True,check_duplicates=True)
        event=threading.Event()
        app=SimpleNamespace(hf_token='',stop_event=event,processes=ProcessRegistry(event),
                            events=queue.Queue(),process_lock=threading.Lock(),
                            _resolve_device=lambda *_:'cpu',_kill=kill_owned_process)
        seen=[]
        def asr(track,output,cfg,python,device):
            # Use a harmless fixture child in place of the large recognition model.
            seen.append((track.diarize,track.path.name,track.path.is_file()))
            return [str(python),'-X','utf8','-c',
                    "from pathlib import Path;import sys;Path(sys.argv[1]).write_text("
                    "'[00:00:00.500] SPEAKER_00: sample utterance\\n',encoding='utf-8')",str(output)]
        with patch('parallel_job.media_binary',side_effect=lambda name,*_:
                   ffprobe if name=='ffprobe' else ffmpeg), \
             patch('parallel_job.build_asr_command',side_effect=asr):
            parallel_worker(app,plan,Config(),Path(sys.executable),ffmpeg)
        self.assertEqual(seen,[(True,'stream0_ch1.wav',True),
                               (False,'echo_reduced_meeting.wav',True)])
        folder=next(plan.output_root.iterdir())
        manifest=json.loads((folder/'tracks_meeting.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['status'],'完了')
        self.assertGreater(manifest['echo']['stats']['applied_blocks'],0)
        self.assertEqual(manifest['echo']['candidates'],1)
        self.assertTrue((folder/'echo_reduced_meeting.wav').exists())
        self.assertEqual(source.read_bytes(),before)
        self.assertFalse(app.processes.active())

    def test_cancellation_and_existing_output_are_safe(self):
        n=dsp.BLOCK+1000
        reference=self.wav('ref.wav',np.zeros(n))
        target=self.wav('mic.wav',self.rng.normal(0,.03,n))
        dest=self.root/'clean.wav'
        calls=[0]
        def check():
            calls[0]+=1
            if calls[0]>=2:
                raise InterruptedError()
        with self.assertRaises(InterruptedError):
            dsp.reduce_wav(reference,target,dest,check=check)
        self.assertFalse(dest.exists())
        dest.write_bytes(b'keep')
        with self.assertRaises(ValueError):
            dsp.reduce_wav(reference,target,dest)
        self.assertEqual(dest.read_bytes(),b'keep')

if __name__=='__main__':
    unittest.main()
