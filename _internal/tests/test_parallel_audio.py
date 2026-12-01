"""Parallel participant audio: pure orchestration and real FFmpeg integration."""
from array import array
import csv
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from core import Config
from parallel_audio import (Track, ParallelPlan, scan_tracks, parse_offset, read_track,
    chronological, render_text, render_csv, execute_parallel, mix_audio, source_name_suffix)
from parallel_job import build_asr_command
from engines.parallel_track_support import TrackItem, render_single_track, pcm_is_silent, DEFAULT_MAX_CHARS, DEFAULT_MAX_SECONDS
from engines import parallel_asr
from transcript_tools import transcript_rows

def wav(path,ms,amplitude,rate=48000):
    samples=array('h',[amplitude])*round(ms*rate/1000)
    with wave.open(str(path),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(rate)
        stream.writeframes(samples.tobytes())

class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.source=self.root/'craig-123-para';self.source.mkdir()
        self.a=self.source/'1-参加者 A.aac'
        self.b=self.source/'2-peco_25.aac'
        self.c=self.source/'9-silent.aac'
        for path in (self.a,self.b,self.c):
            path.write_bytes(b'original '+path.name.encode('utf-8'))
        self.output=self.root/'out'

    def plan(self,**kwargs):
        return ParallelPlan(self.source,self.output,scan_tracks(self.source),**kwargs)

    def test_scan_direct_audio_natural_order_and_duplicate_labels(self):
        (self.source/'10-peco_25.flac').write_bytes(b'data')
        (self.source/'3-別の話者.ogg').write_bytes(b'data')
        (self.source/'ignore.txt').write_text('not audio')
        (self.source/'nested').mkdir()
        (self.source/'nested'/'hidden.aac').write_bytes(b'data')
        tracks=scan_tracks(self.source)
        self.assertEqual([t.path.name for t in tracks],
            [self.a.name,self.b.name,'3-別の話者.ogg',self.c.name,'10-peco_25.flac'])
        self.assertEqual([t.speaker for t in tracks],
            ['参加者 A','peco_25','別の話者','silent','peco_25 (2)'])
        self.assertEqual(scan_tracks(self.source,strip_prefix=False)[0].speaker,'1-参加者 A')

    def test_offset_limits_rounding_and_speaker_validation(self):
        self.assertEqual(parse_offset('1.2345'),1235)
        self.assertEqual(parse_offset('0'),0)
        for v in ('-0.01','nan','inf','86400.001','abc'):
            with self.subTest(v=v),self.assertRaises(ValueError):parse_offset(v)
        plan=self.plan()
        for speaker in ('','bad:name','bad\nname','peco_25'):
            with self.subTest(speaker=speaker),self.assertRaises(ValueError):
                replace(plan,tracks=(replace(plan.tracks[0],speaker=speaker),*plan.tracks[1:])).validate()

    def test_ties_offsets_and_text_survive_in_txt_and_csv(self):
        a=self.root/'a.txt';b=self.root/'b.txt'
        a.write_text('[00:00:03.250] SPEAKER_00: こんにちは\\path\n'
                     '[00:00:05.000] SPEAKER_00: 同時です\n',encoding='utf-8')
        b.write_text('[00:00:02.5] SPEAKER_07: 割り込み: hello\n'
                     '[00:00:04.250] UNKNOWN: 同時です\n',encoding='utf-8')
        rows=chronological(read_track(a,Track(self.a,'A'),0)+read_track(b,Track(self.b,'B',750),1))
        self.assertEqual([(u.time_ms,u.speaker) for u in rows],[(3250,'A'),(3250,'B'),(5000,'A'),(5000,'B')])
        out=self.root/'merged.txt';out.write_text(render_text(rows),encoding='utf-8')
        self.assertEqual([u['text'] for u in transcript_rows(out)], [u.text for u in rows])
        table=list(csv.DictReader(io.StringIO(render_csv(rows))))
        self.assertEqual([u['source_file'] for u in table],[self.a.name,self.b.name,self.a.name,self.b.name])
        self.assertEqual(table[1]['text'],'割り込み: hello')

    def test_whole_job_success_silent_track_and_immutable_originals(self):
        plan=self.plan(mix=True)
        original={p:p.read_bytes() for p in (self.a,self.b,self.c)}
        def recognize(track,path,index,total):
            path.write_text('' if index==2 else f'[00:00:0{2-index}.000] SPEAKER_00: text-{index}\n',encoding='utf-8-sig')
        def mix(tracks,path):
            self.assertEqual(tuple(tracks),plan.tracks)
            path.write_bytes(b'mix')
        result=execute_parallel(plan,transcribe=recognize,mix=mix)
        self.assertEqual(result.status,'完了')
        self.assertEqual([u.speaker for u in result.rows],['peco_25','参加者 A'])
        for name in ('merged_craig-123-para.txt','merged_craig-123-para.csv','mix_craig-123-para.m4a'):self.assertTrue((result.folder/name).is_file())
        info=json.loads((result.folder/'tracks_craig-123-para.json').read_text(encoding='utf-8'))
        self.assertEqual(info['tracks'][2]['status'],'no_speech')
        self.assertEqual(info['source_name'],self.source.name)
        self.assertEqual(info['output_name_suffix'],self.source.name)
        self.assertEqual({p.name for p in result.folder.iterdir()},
            {'merged_craig-123-para.txt','merged_craig-123-para.csv',
             'mix_craig-123-para.m4a','tracks_craig-123-para.json','tracks_craig-123-para'})
        self.assertTrue(all((result.folder/p).is_file() for p in info['outputs']))
        self.assertEqual(info['tracks'][0]['transcript'],
            'tracks_craig-123-para/001-参加者 A.txt')
        self.assertTrue(all((result.folder/t['transcript']).is_file() for t in info['tracks']))
        self.assertEqual(info['transcript_status'],'complete')
        self.assertEqual(info['mix_status'],'complete')
        self.assertTrue(all(p.read_bytes()==data for p,data in original.items()))
        self.assertNotEqual(execute_parallel(plan,transcribe=recognize,mix=mix).folder,result.folder)

    def test_partial_never_publishes_full_name_and_keeps_mix(self):
        def recognize(track,path,index,total):
            if index==1:raise RuntimeError('broken track')
            path.write_text('[00:00:01.125] SPEAKER_00: okay\n',encoding='utf-8')
        result=execute_parallel(self.plan(mix=True),transcribe=recognize,
            mix=lambda tracks,path:path.write_bytes(b'mix'))
        self.assertEqual(result.status,'一部完了')
        self.assertFalse((result.folder/'merged_craig-123-para.txt').exists())
        for name in ('merged_partial_craig-123-para.txt','merged_partial_craig-123-para.csv','mix_craig-123-para.m4a'):
            self.assertTrue((result.folder/name).exists())
        self.assertEqual(len(result.rows),2)
        self.assertEqual(json.loads((result.folder/'tracks_craig-123-para.json').read_text(encoding='utf-8'))['tracks'][1]['status'],'failed')

    def test_cancellation_keeps_successful_tracks_and_marks_partial(self):
        cancel=threading.Event()
        def recognize(track,path,index,total):
            path.write_text('[00:00:00.000] SPEAKER_00: done\n')
            cancel.set()
        result=execute_parallel(self.plan(),transcribe=recognize,cancel=cancel)
        self.assertEqual(result.status,'中止')
        self.assertEqual(len(result.rows),1)
        self.assertFalse((result.folder/'merged_craig-123-para.txt').exists())
        self.assertTrue((result.folder/'merged_partial_craig-123-para.txt').exists())

    def test_mix_only_no_asr_and_all_silent_csv_has_header(self):
        result=execute_parallel(self.plan(transcript=False,mix=True),
                               mix=lambda tracks,path:path.write_bytes(b'mix'))
        self.assertEqual(result.status,'完了')
        self.assertFalse((result.folder/'tracks_craig-123-para').exists())
        self.assertFalse((result.folder/'merged_craig-123-para.txt').exists())
        result=execute_parallel(self.plan(),transcribe=lambda track,path,i,n:path.write_text(''))
        self.assertEqual(result.status,'完了')
        self.assertEqual(result.rows,())
        content=(result.folder/'merged_craig-123-para.csv').read_text(encoding='utf-8-sig')
        self.assertTrue(content.startswith('timestamp,speaker,text,source_file'))
        self.assertEqual(list(csv.DictReader(io.StringIO(content))),[])

    def test_failure_to_mix_does_not_discard_transcript(self):
        def fail_mix(tracks,path):raise RuntimeError('failed mix')
        result=execute_parallel(self.plan(mix=True),
            transcribe=lambda track,path,i,n:path.write_text('[00:00:00] SPEAKER_00: ok\n'),
            mix=fail_mix)
        self.assertEqual(result.status,'一部完了')
        self.assertTrue((result.folder/'merged_craig-123-para.txt').is_file())
        self.assertFalse((result.folder/'mix_craig-123-para.m4a').exists())

    def test_command_uses_current_model_and_no_diarization_flags(self):
        for profile in ('openai-res','faster-res','faster-pya','qwen-res','qwen-pya'):
            with self.subTest(profile=profile):
                cfg=Config(profile=profile)
                cmd=build_asr_command(Track(self.a,'A'),self.output/'x.txt',cfg,Path(sys.executable),'cpu')
                self.assertTrue(any(arg.endswith('parallel_asr.py') for arg in cmd))
                self.assertEqual(cmd[cmd.index('--profile')+1],profile)
                self.assertNotIn('--speakers',cmd)
                self.assertNotIn('--diarization-unit',cmd)
                if profile.startswith('qwen'):
                    self.assertEqual(cmd[cmd.index('--aligner')+1],cfg.qwen_aligner)

    def test_source_suffix_preserves_unicode_and_disambiguates_long_names(self):
        self.assertEqual(source_name_suffix(self.root/'会議 音声'),'会議 音声')
        first=source_name_suffix(self.root/('long-'+'a'*100+'x'))
        second=source_name_suffix(self.root/('long-'+'a'*100+'y'))
        self.assertLessEqual(len(first),80)
        self.assertNotEqual(first,second)
        self.assertEqual(first,source_name_suffix(self.root/('long-'+'a'*100+'x')))

    def test_default_grouping_relaxes_fragmentation_but_preserves_caption_settings(self):
        # Closely spaced words in an eight-second statement should remain together
        # by default, while an intentional caption-length setting can split it.
        items=[TrackItem(i*0.5,(i+1)*0.5,'UNKNOWN','あ') for i in range(16)]
        natural=render_single_track(items)
        captions=render_single_track(items,max_chars=56,max_seconds=6.0)
        self.assertEqual(len(natural),1)
        self.assertEqual(len(captions),2)
        self.assertEqual(natural[0].split(': ',1)[1],'あ'*16)
        self.assertEqual(''.join(line.split(': ',1)[1] for line in captions),'あ'*16)
        cfg=Config()
        track=Track(self.a,'A')
        cmd=build_asr_command(track,self.output/'x.txt',cfg,Path(sys.executable),'cpu')
        self.assertEqual(int(cmd[cmd.index('--max-chars')+1]),DEFAULT_MAX_CHARS)
        self.assertEqual(float(cmd[cmd.index('--max-seconds')+1]),DEFAULT_MAX_SECONDS)
        cfg=replace(cfg,caption_split=True,caption_max_chars=32,caption_max_seconds=4.0)
        cmd=build_asr_command(track,self.output/'x.txt',cfg,Path(sys.executable),'cpu')
        self.assertEqual(int(cmd[cmd.index('--max-chars')+1]),32)
        self.assertEqual(float(cmd[cmd.index('--max-seconds')+1]),4.0)
        # A substantial pause still creates a distinct utterance.
        separate=render_single_track([TrackItem(0,1,'UNKNOWN','はい'),
                                       TrackItem(2,3,'UNKNOWN','次の発言')])
        self.assertEqual(len(separate),2)

    def test_single_track_ms_and_silent_pcm(self):
        silence=self.root/'silence.wav';wav(silence,100,0)
        self.assertTrue(pcm_is_silent(silence))
        wav(silence,100,1)
        self.assertFalse(pcm_is_silent(silence))
        rows=render_single_track([TrackItem(2.125,2.3,'UNKNOWN','先'),TrackItem(3.8,4.1,'UNKNOWN','後')])
        self.assertEqual(rows,['[00:00:02.125] SPEAKER_00: 先','[00:00:03.800] SPEAKER_00: 後'])

    def test_asr_worker_dispatches_without_diarization(self):
        from engines import segment_resemblyzer as res, pyannote_backend as pya, openai_resemblyzer as op
        def decode(ffmpeg,source,out):wav(out,500,100,rate=16000)
        item=[TrackItem(0.1,0.3,'UNKNOWN','speech')]
        for profile in ('openai-res','faster-res','faster-pya','qwen-res','qwen-pya'):
            with self.subTest(profile=profile):
                output=self.root/f'{profile}.txt'
                backend=pya if profile.endswith('pya') else res
                with patch.object(op,'create_transcript',return_value=['[00:00:00.100] SPEAKER_00: speech']) as openai, \
                     patch.object(backend,'check_ffmpeg',return_value='ffmpeg'), \
                     patch.object(backend,'extract_audio',side_effect=decode), \
                     patch.object(backend,'transcribe_whisper_words',return_value=item) as faster, \
                     patch.object(backend,'transcribe_qwen_words',return_value=item) as qwen, \
                     patch.object(res,'get_resemblyzer_speaker_turns',side_effect=AssertionError('unexpected diarization')), \
                     patch.object(pya,'load_diarization_pipeline',side_effect=AssertionError('unexpected diarization')):
                    code=parallel_asr.main([str(self.a),'--output',str(output),'--profile',profile,
                                           '--device','cpu','--model','test','--aligner','align'])
                self.assertEqual(code,0)
                self.assertIn('00:00:00.100',output.read_text(encoding='utf-8-sig'))
                call=openai if profile.startswith('openai') else qwen if profile.startswith('qwen') else faster
                self.assertTrue(call.call_args.kwargs['single_track'])

class RealMixTests(unittest.TestCase):
    def setUp(self):
        self.ffmpeg=shutil.which('ffmpeg')
        if not self.ffmpeg:
            if os.environ.get('PARALLEL_REQUIRE_FFMPEG')=='1':self.fail('FFmpeg required')
            self.skipTest('FFmpeg not installed')
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def samples(self,path):
        with wave.open(str(path),'rb') as out:
            self.assertEqual(out.getnchannels(),1)
            self.assertEqual(out.getframerate(),48000)
            data=array('h');data.frombytes(out.readframes(out.getnframes()))
            return data

    def test_mix_longest_delay_overlap_and_no_gain_change(self):
        a,b,out=(self.root/p for p in ('a.wav','b.wav','mix.wav'))
        wav(a,300,4000);wav(b,500,8000)
        tracks=(Track(a,'A'),Track(b,'B',150))
        mix_audio(tracks,out,ffmpeg=self.ffmpeg,fmt='wav',channels=1)
        data=self.samples(out)
        self.assertLessEqual(abs(len(data)-31200),2)
        for ms,expected in ((50,4000),(220,12000),(450,8000),(620,8000)):
            self.assertLess(abs(data[ms*48]-expected),120)
        with self.assertRaises(ValueError):
            mix_audio(tracks,out,ffmpeg=self.ffmpeg,fmt='wav',channels=1)

    def test_mix_peak_limit_and_single_track(self):
        a,b,out=(self.root/p for p in ('a.wav','b.wav','mix.wav'))
        wav(a,200,28000);wav(b,200,28000)
        mix_audio((Track(a,'A'),Track(b,'B')),out,ffmpeg=self.ffmpeg,fmt='wav',channels=1)
        data=self.samples(out)
        self.assertLessEqual(max(abs(v) for v in data),31200)
        self.assertGreater(max(abs(v) for v in data),25000)
        single=self.root/'single.wav'
        mix_audio((Track(a,'A'),),single,ffmpeg=self.ffmpeg,fmt='wav',channels=1)
        self.assertLessEqual(abs(len(self.samples(single))-9600),2)

    def test_aac_inputs_and_different_lengths(self):
        a,b=(self.root/p for p in ('a.wav','b.wav'))
        wav(a,200,1000);wav(b,500,1500)
        aac=[]
        for source in (a,b):
            path=source.with_suffix('.aac')
            subprocess.run([self.ffmpeg,'-hide_banner','-loglevel','error','-y','-i',str(source),
                            '-c:a','aac',str(path)],check=True,capture_output=True)
            aac.append(path)
        out=self.root/'mix.wav'
        mix_audio(tuple(Track(p,p.stem) for p in aac),out,ffmpeg=self.ffmpeg,fmt='wav',channels=1)
        data=self.samples(out)
        self.assertGreaterEqual(len(data),24000)
        self.assertLess(len(data),30000)

if __name__=='__main__':
    unittest.main()
