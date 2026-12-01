"""Channel selection and lossless-media integration (no speech model required)."""
from array import array
from dataclasses import replace
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from channel_audio import parse_audio_channels, probe_audio_channels, extract_channel
from core import Config, supported_file, SUPPORTED_EXTENSIONS
from parallel_audio import Track, ParallelPlan, read_track, chronological, execute_parallel, scan_tracks
from parallel_job import build_asr_command
from engines import openai_resemblyzer,segment_resemblyzer,pyannote_backend
from engines.worker_io import extract_pcm_audio

class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.media=self.root/'meeting.mov'
        self.media.write_bytes(b'sample')
    def test_parse_four_mono_and_single_four_channel_and_stereo(self):
        def s(index,channels):return dict(index=index,channels=channels,sample_rate='48000')
        channels=parse_audio_channels({'streams':[s(i,1) for i in (1,2,4,7)]})
        self.assertEqual([(c.stream,c.channel) for c in channels],[(1,0),(2,0),(4,0),(7,0)])
        self.assertEqual([(c.stream,c.channel) for c in parse_audio_channels({'streams':[s(2,4)]})],
                         [(2,0),(2,1),(2,2),(2,3)])
        labels=parse_audio_channels({'streams':[s(1,2)]})
        self.assertIn('/ L ',labels[0].label);self.assertIn('/ R ',labels[1].label)
        for streams in ([],[s(1,65)],[s(1,1),s(1,1)]):
            with self.assertRaises(ValueError):parse_audio_channels({'streams':streams})
    def test_plan_preserves_namespaces_and_source_label(self):
        tracks=(Track(self.media,'PC',0,1,0,True),
                Track(self.media,'自分',0,1,1,False))
        plan=ParallelPlan(self.root,self.root/'output',tracks,source_file=self.media)
        plan.validate()
        with self.assertRaises(ValueError):
            replace(plan,tracks=(tracks[0],replace(tracks[1],channel=0))).validate()
        with self.assertRaises(ValueError):
            replace(plan,source_file=None).validate()
        def recognize(track,path,index,total):
            if index==0:
                path.write_text('[00:00:00.125] SPEAKER_00: A\n[00:00:01.002] SPEAKER_01: B\n',encoding='utf-8')
            else:
                path.write_text('[00:00:00.125] SPEAKER_00: C\n',encoding='utf-8')
        result=execute_parallel(plan,transcribe=recognize)
        self.assertEqual(result.status,'完了')
        self.assertEqual([r.speaker for r in result.rows],['PC / SPEAKER_00','自分','PC / SPEAKER_01'])
        self.assertEqual([r.time_ms for r in result.rows],[125,125,1002])
        self.assertIn('stream 1 CH1',result.rows[0].source_file)
        self.assertTrue((result.folder/'merged_meeting.txt').exists())
        manifest=json.loads((result.folder/'tracks_meeting.json').read_text())
        self.assertEqual(manifest['tracks'][1]['channel'],1)
        self.assertFalse(manifest['tracks'][1]['diarize'])
        self.assertEqual(self.media.read_bytes(),b'sample')

    def test_partial_diarization_retains_rows_but_marks_merge_partial(self):
        plan=ParallelPlan(self.root,self.root/'output',(Track(self.media,'PC',0,1,0,True),),source_file=self.media)
        def recognize(track,path,index,total):
            path.write_text('[00:00:00.125] UNKNOWN: test\n',encoding='utf-8')
            return '話者分離注意'
        result=execute_parallel(plan,transcribe=recognize)
        self.assertEqual(result.status,'一部完了')
        self.assertEqual(result.rows[0].speaker,'PC / UNKNOWN')
        self.assertTrue((result.folder/'merged_partial_meeting.txt').exists())
        self.assertFalse((result.folder/'merged_meeting.txt').exists())
    def test_all_engine_commands_and_millisecond_mode(self):
        for profile in ('openai-res','faster-res','faster-pya','qwen-res','qwen-pya'):
            cfg=Config(profile=profile)
            path=self.root/'mono.wav'
            for diarize in (False,True):
                cmd=build_asr_command(Track(path,'PC',diarize=diarize),
                    self.root/'result.txt',cfg,Path(sys.executable),'cpu')
                self.assertEqual('--timestamp-ms' in cmd,diarize)
                if diarize:
                    self.assertEqual(cmd[cmd.index('--caption-max-chars')+1],'80')
                    self.assertEqual(float(cmd[cmd.index('--caption-max-seconds')+1]),10.)
                self.assertEqual(any(x.endswith('parallel_asr.py') for x in cmd),not diarize)
        for engine in (openai_resemblyzer,segment_resemblyzer,pyannote_backend):
            legacy = '00:00:01' if engine is openai_resemblyzer else '0:00:01'
            self.assertEqual(engine.format_timestamp(1.234), legacy)
            self.assertEqual(engine.format_timestamp(1.234,True),'00:00:01.234')
        self.assertEqual(Config().self_speaker_name,'自分')
        with self.assertRaises(ValueError):Config(self_speaker_name='a:b').validate()

class RealChannelTests(unittest.TestCase):
    def setUp(self):
        self.ffmpeg=shutil.which('ffmpeg')
        self.ffprobe=shutil.which('ffprobe')
        if not self.ffmpeg or not self.ffprobe:
            if os.environ.get('CHANNEL_REQUIRE_FFMPEG')=='1':self.fail('FFmpeg/FFprobe required')
            self.skipTest('FFmpeg/FFprobe not installed')
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def ff(self,*args):
        subprocess.run([self.ffmpeg,'-hide_banner','-loglevel','error','-y',*map(str,args)],
                        check=True,capture_output=True,timeout=30)
    def wav(self,name,values,channels=1):
        path=self.root/name
        with wave.open(str(path),'wb') as w:
            w.setnchannels(channels);w.setsampwidth(2);w.setframerate(48000)
            w.writeframes(array('h',values).tobytes())
        return path
    def samples(self,path):
        with wave.open(str(path),'rb') as w:
            self.assertEqual(w.getnchannels(),1)
            self.assertEqual(w.getframerate(),48000)
            a=array('h');a.frombytes(w.readframes(w.getnframes()))
            return a
    def test_flac_is_supported_and_decoded_by_existing_asr_path(self):
        source=self.wav('source.wav',[5000]*48000)
        flac=self.root/'会議.flac'
        self.ff('-i',source,'-c:a','flac',flac)
        self.assertIn('.flac',SUPPORTED_EXTENSIONS)
        self.assertTrue(supported_file(flac))
        self.assertIn(flac,[t.path for t in scan_tracks(self.root)])
        result=self.root/'decoded.wav'
        extract_pcm_audio(self.ffmpeg,flac,result)
        with wave.open(str(result),'rb') as w:
            self.assertEqual(w.getframerate(),16000)
            self.assertEqual(w.getnchannels(),1)
            self.assertEqual(w.getnframes(),16000)
        c=probe_audio_channels(flac,self.ffprobe)[0]
        data=self.samples(extract_channel(flac,self.root/'flac-ch.wav',c.stream,c.channel,ffmpeg=self.ffmpeg))
        self.assertEqual(len(data),48000);self.assertAlmostEqual(data[12000],5000,delta=30)
    def test_stereo_and_four_channel_pcm_no_crosstalk(self):
        for n in (2,4):
            pattern=[1000*(i+1) for i in range(n)]
            source=self.wav(f'{n}ch.wav',pattern*24000,n)
            channels=probe_audio_channels(source,self.ffprobe)
            self.assertEqual(len(channels),n)
            for i,c in enumerate(channels):
                output=extract_channel(source,self.root/f'{n}-{i}.wav',c.stream,c.channel,ffmpeg=self.ffmpeg)
                data=self.samples(output)
                self.assertEqual(len(data),24000)
                self.assertAlmostEqual(data[12000],pattern[i],delta=30)
    def test_mov_four_mono_streams_and_delayed_stream_alignment(self):
        inputs=[self.wav(f's{i}.wav',[1000*(i+1)]*48000) for i in range(4)]
        movie=self.root/'4mono.mov'
        args=['-f','lavfi','-i','color=size=64x64:rate=10:duration=2']
        for i,path in enumerate(inputs):
            if i==3:args+=['-itsoffset','0.25']
            args+=['-i',str(path)]
        args+=['-map','0:v:0']
        for i in range(1,5):args+=['-map',f'{i}:a:0']
        self.ff(*args,'-c:v','mpeg4','-c:a','pcm_s16le',movie)
        channels=probe_audio_channels(movie,self.ffprobe)
        self.assertEqual([(c.stream,c.channel) for c in channels],[(1,0),(2,0),(3,0),(4,0)])
        for i,c in enumerate(channels):
            data=self.samples(extract_channel(movie,self.root/f'mono{i}.wav',c.stream,c.channel,ffmpeg=self.ffmpeg))
            if i==3:
                self.assertGreaterEqual(len(data),59000)
                self.assertLess(abs(data[4000]),10)
                self.assertAlmostEqual(data[18000],4000,delta=30)
            else:
                self.assertAlmostEqual(data[12000],1000*(i+1),delta=30)

if __name__=='__main__':
    unittest.main()
