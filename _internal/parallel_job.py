"""Bridge a parallel-audio plan into the existing GUI worker lifecycle."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import json
import wave
import subprocess
import tempfile
import threading
import traceback

from core import BASE, CODE_DIR, BY_ID, env_python, redact, build_command
from engine_progress import EngineUpdate, parse_engine_line
from engines.parallel_track_support import timestamp_ms, DEFAULT_MAX_CHARS, DEFAULT_MAX_SECONDS
from media_tools import media_binary
from channel_audio import probe_audio_channels, extract_channel
from engines.parallel_track_support import pcm_is_silent
from parallel_audio import execute_parallel, mix_audio
from process_control import check_cancel, owned_process
from term_hints import apply_hint_environment

def selected_model(cfg):
    asr=BY_ID[cfg.profile].asr
    return cfg.model_openai if asr=='openai' else cfg.model_faster if asr=='faster' else cfg.qwen_model

def build_asr_command(track,output,cfg,python,device):
    cfg.validate()
    if track.diarize:
        # Bound diarized runs as well as fixed-speaker runs. The engine's
        # existing timed caption partitioner preserves text and uses actual
        # word times where available; unusually long unsplit ASR segments
        # may require estimated subdivision. Explicit settings take priority.
        bounded=replace(cfg,txt_blank_lines=0,caption_split=True,
                        caption_max_chars=cfg.caption_max_chars if cfg.caption_split else DEFAULT_MAX_CHARS,
                        caption_max_seconds=cfg.caption_max_seconds if cfg.caption_split else DEFAULT_MAX_SECONDS)
        return build_command(track.path, output, bounded, python, device)+['--timestamp-ms']
    asr=BY_ID[cfg.profile].asr
    cmd=[str(python),'-X','utf8','-u',str(CODE_DIR/'engines'/'parallel_asr.py'),
         str(track.path),'--output',str(output),'--profile',cfg.profile,
         '--device',device,'--model',selected_model(cfg).strip(),
         '--language',cfg.language.strip(),'--blank-lines','0',
         '--max-chars',str(cfg.caption_max_chars if cfg.caption_split else DEFAULT_MAX_CHARS),
         '--max-seconds',str(cfg.caption_max_seconds if cfg.caption_split else DEFAULT_MAX_SECONDS)]
    if asr=='faster' and cfg.compute_type!='auto':
        cmd+=['--compute-type',cfg.compute_type]
    if asr=='qwen':
        cmd+=['--aligner',cfg.qwen_aligner.strip(),'--max-tokens',str(cfg.qwen_max_tokens)]
    return cmd

def start_parallel(app,plan):
    """Called on the Tk owner thread. No setup or model download in the dialog."""
    from unified_gui import show_error
    if app.busy:
        show_error(app.root,'別の処理を実行中です。')
        return False
    try:
        plan.validate()
        cfg=replace(app.config,python_overrides=dict(app.config.python_overrides))
        cfg.validate()
        # Pyannote profile is allowed, but its diarization credentials/models
        # are irrelevant to one-speaker tracks. Reuse the profile's ASR runtime.
        python=env_python(cfg.profile,cfg) if plan.transcript else None
        if python is not None and not python.is_file():
            raise ValueError('選択中の音声認識方式をセットアップしてください。')
        if (plan.transcript and any(t.diarize for t in plan.tracks) and
                BY_ID[cfg.profile].diarizer=='pyannote' and not getattr(app,'hf_token','')):
            raise ValueError('話者分離を使う場合はHugging Faceトークンを設定してください。')
        if not app._require_media_tools():
            return False
        ffmpeg=media_binary('ffmpeg',python)
        if not ffmpeg:
            raise ValueError('FFmpegが利用できません。録音環境をセットアップしてください。')
    except (OSError,ValueError) as exc:
        show_error(app.root,str(exc))
        return False
    app._begin_work()
    app.watch_mode=False
    app._set_busy(True,'パラレル音声を処理中…')
    if plan.transcript:
        app._reset_recognition_preview()
    app.worker=threading.Thread(target=parallel_worker,
        args=(app,plan,cfg,python,ffmpeg),daemon=True,name='parallel-audio')
    app.worker.start()
    return True

def parallel_worker(app,plan,cfg,python,ffmpeg):
    """All Tk changes are posted to the GUI queue; Stop uses the owned registry."""
    from unified_gui import utf8_child_env, human_readable_engine_progress
    token=getattr(app,'hf_token','')
    temporary=None
    def log(message):
        app.events.put(('log',redact(str(message),token)+'\n'))
    def report(message):
        log(message)
        app.events.put(('status',redact(str(message),token)))
    try:
        device=app._resolve_device(cfg,python) if plan.transcript else ''
        asr=BY_ID[cfg.profile].asr if plan.transcript else ''
        model=selected_model(cfg) if plan.transcript else ''
        extracted={}
        cleaned=None
        if plan.source_file is not None:
            ffprobe=media_binary('ffprobe',python)
            if not ffprobe:
                raise ValueError('音声チャンネル検出にFFprobeが必要です。')
            actual={(c.stream,c.channel) for c in probe_audio_channels(plan.source_file,ffprobe,
                cancel=app.stop_event,registry=app.processes)}
            if any((t.stream,t.channel) not in actual for t in plan.tracks):
                raise ValueError('音声チャンネル構成が変更されました。ファイルを再選択してください。')
            temporary=tempfile.TemporaryDirectory(prefix='transcriber-channels-')

        def input_track(track):
            if track.stream is None:
                return track
            key=(track.stream,track.channel)
            if key not in extracted:
                output=Path(temporary.name)/f'stream{track.stream}_ch{track.channel+1}.wav'
                report(f'音声チャンネル抽出: {track.source_label}')
                extract_channel(track.path,output,track.stream,track.channel,
                                ffmpeg=ffmpeg,cancel=app.stop_event,registry=app.processes)
                extracted[key]=output
            return replace(track,path=extracted[key],stream=None,channel=None)

        def prepare_echo(reference,target,destination):
            nonlocal cleaned
            ref=input_track(reference).path
            mic=input_track(target).path
            stage=destination.with_name('.'+destination.name+'.part.wav')
            summary=Path(temporary.name)/'echo-report.json'
            cmd=[str(python),'-X','utf8','-u',str(CODE_DIR/'engines'/'echo_reduce.py'),
                 str(ref),str(mic),str(stage),'--report',str(summary)]
            env=utf8_child_env()
            env['PYTHONPATH']=str(CODE_DIR)
            env.pop('HF_TOKEN',None)
            # Prevent oversubscription of the BLAS used by the bounded DSP.
            for key in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS'):
                env[key]='1'
            flags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name=='nt' else 0
            try:
                app.events.put(('engine-progress',EngineUpdate('マイクの回り込み低減中')))
                with owned_process(app,cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        text=True,encoding='utf-8',errors='replace',cwd=str(BASE),creationflags=flags,env=env) as proc:
                    with app.process_lock:
                        app.active_process=proc
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if line.startswith('ECHO_PROGRESS '):
                            parts=line.split()
                            if len(parts)==3:
                                done,total=int(parts[1]),int(parts[2])
                                if 0<=done<=total and total:
                                    app.events.put(('engine-progress',EngineUpdate('マイクの回り込み低減中',fraction=done/total)))
                        else:
                            log(line.rstrip())
                        if app.stop_event.is_set() and proc.poll() is None:
                            app._kill(proc)
                    rc=proc.wait()
                check_cancel(app.stop_event)
                if rc or not stage.is_file() or not summary.is_file() or summary.stat().st_size>65536:
                    raise RuntimeError('回り込み低減処理に失敗しました。認識環境のNumPyとログを確認してください。')
                stats=json.loads(summary.read_text(encoding='utf-8'))
                with wave.open(str(mic),'rb') as original, wave.open(str(stage),'rb') as output:
                    if (output.getnchannels(),output.getsampwidth(),output.getframerate(),output.getnframes()) != (
                            1,2,48000,original.getnframes()):
                        raise RuntimeError('回り込み低減後の音声長または形式が一致しません。')
                if (not isinstance(stats,dict) or stats.get('version')!=1 or
                        type(stats.get('applied_blocks')) is not int or type(stats.get('blocks')) is not int or
                        not 0<=stats['applied_blocks']<=stats['blocks']):
                    raise RuntimeError('回り込み低減結果の記録を確認できません。')
                check_cancel(app.stop_event)
                if destination.exists():
                    raise FileExistsError('低減済み音声の出力先に既存ファイルがあります。')
                if os.name=='nt':
                    os.rename(stage,destination)
                else:
                    os.link(stage,destination)
                cleaned=destination
                report(f"回り込み低減: {stats['applied_blocks']}/{stats['blocks']}区間、音量差 {stats.get('rms_change_db')} dB（声の分離精度ではありません）")
                return stats
            finally:
                with app.process_lock:
                    app.active_process=None
                stage.unlink(missing_ok=True)

        def recognize(track,output,index,total):
            check_cancel(app.stop_event)
            prepared=input_track(track)
            if plan.echo_reduce and (track.stream,track.channel)==plan.echo_target:
                if cleaned is None:
                    raise RuntimeError('低減済み音声がありません。')
                prepared=replace(prepared,path=cleaned)
            if track.stream is not None and pcm_is_silent(prepared.path):
                output.write_text('',encoding='utf-8')
                return
            cmd=build_asr_command(prepared,output,cfg,python,device)
            env=utf8_child_env()
            # Engine scripts import shared modules from _internal; do not inherit
            # an unrelated PYTHONPATH or send a stored diarization token.
            env['PYTHONPATH']=str(CODE_DIR)
            env.pop('HF_TOKEN',None)
            if track.diarize and BY_ID[cfg.profile].diarizer=='pyannote' and token:
                env['HF_TOKEN']=token
            apply_hint_environment(env,cfg)
            if hasattr(app,'resource_control_file'):
                env['TRANSCRIBER_RESOURCE_CONTROL']=str(app.resource_control_file)
            flags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name=='nt' else 0
            stage=f'パラレル音声 {index+1}/{total} · {track.speaker}'
            app.events.put(('engine-progress',EngineUpdate(stage,fraction=index/total)))
            warning=''
            try:
                with owned_process(app,cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                        text=True,encoding='utf-8',errors='replace',cwd=str(BASE),
                        creationflags=flags,bufsize=1,env=env) as proc:
                    with app.process_lock:
                        app.active_process=proc
                    if hasattr(app,'cpu_limit'):
                        try:
                            log('[CPU] '+app.cpu_limit.attach(proc.pid,cfg.cpu_limit_percent))
                        except OSError as exc:
                            log(f'[CPU] 上限制御の適用失敗: {exc}')
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        safe=redact(line,token)
                        if track.diarize and ('話者特徴量の取得失敗' in safe or '話者区間を検出できませんでした' in safe):
                            warning='話者分離結果を確認してください。'
                        update=parse_engine_line(safe)
                        if update is not None:
                            fraction=((index+max(0.,min(1.,update.fraction)))/total
                                      if update.fraction is not None else None)
                            # Track-local preview is intentionally not appended:
                            # the final preview is only the sorted common timeline.
                            app.events.put(('engine-progress',EngineUpdate(
                                stage,fraction=fraction,detail=update.stage+' '+update.detail)))
                            if not safe.startswith('@@SETUP_PROGRESS@@'):
                                log(human_readable_engine_progress(update))
                        else:
                            log(safe.rstrip('\n'))
                        if app.stop_event.is_set() and proc.poll() is None:
                            app._kill(proc)
                    code=proc.wait()
                check_cancel(app.stop_event)
                if code!=0 or not output.is_file():
                    raise RuntimeError(f'音声認識終了コード {code}。ログと途中結果を確認してください。')
                return warning
            finally:
                if hasattr(app,'cpu_limit'):
                    app.cpu_limit.close()
                with app.process_lock:
                    app.active_process=None

        def mix(tracks,destination):
            app.events.put(('engine-progress',EngineUpdate('同期Mix音声を生成中')))
            return mix_audio(tuple(input_track(t) for t in tracks),destination,ffmpeg=ffmpeg,fmt=plan.mix_format,
                bitrate=plan.bitrate,channels=plan.channels,sample_rate=plan.sample_rate,
                cancel=app.stop_event,registry=app.processes)
        result=execute_parallel(plan,transcribe=recognize if plan.transcript else None,
            mix=mix if plan.mix else None,prepare_echo=prepare_echo if plan.echo_reduce else None,
            cancel=app.stop_event,report=report,
            model=model,asr=asr,device=device)
        # Preview contains original labels, common offsets and both simultaneous
        # utterances, not raw recognition in per-track processing order.
        if plan.transcript:
            for start in range(0,len(result.rows),50):
                snippet='\n'.join(f'[{timestamp_ms(u.time_ms)}] {u.speaker}: {u.text}'
                                  for u in result.rows[start:start+50])
                app.events.put(('engine-progress',EngineUpdate('時系列Merge',snippet=snippet)))
        if result.errors:
            app.events.put(('errorlog',redact('\n'.join(result.errors),token)))
        app.events.put(('parallel-output',str(result.folder),
                        [str(p) for p in result.files],result.status,plan.transcript))
        app.events.put(('done',f'パラレル音声: {result.status} / 保存先: {result.folder}'))
    except InterruptedError:
        app.events.put(('done','パラレル音声の処理を中止しました。保存済みファイルは保持します。'))
    except Exception as exc:
        app.events.put(('errorlog',redact(traceback.format_exc(),token)))
        app.events.put(('done','パラレル音声の処理に失敗しました: '+redact(str(exc),token)))

    finally:
        if temporary is not None:
            temporary.cleanup()
