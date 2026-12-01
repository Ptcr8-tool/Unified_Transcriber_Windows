"""Bridge a parallel-audio plan into the existing GUI worker lifecycle."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import subprocess
import threading
import traceback

from core import BASE, CODE_DIR, BY_ID, env_python, redact
from engine_progress import EngineUpdate, parse_engine_line
from engines.parallel_track_support import timestamp_ms, DEFAULT_MAX_CHARS, DEFAULT_MAX_SECONDS
from media_tools import media_binary
from parallel_audio import execute_parallel, mix_audio
from process_control import check_cancel, owned_process
from term_hints import apply_hint_environment

def selected_model(cfg):
    asr=BY_ID[cfg.profile].asr
    return cfg.model_openai if asr=='openai' else cfg.model_faster if asr=='faster' else cfg.qwen_model

def build_asr_command(track,output,cfg,python,device):
    cfg.validate()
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
    def log(message):
        app.events.put(('log',redact(str(message),token)+'\n'))
    def report(message):
        log(message)
        app.events.put(('status',redact(str(message),token)))
    try:
        device=app._resolve_device(cfg,python) if plan.transcript else ''
        asr=BY_ID[cfg.profile].asr if plan.transcript else ''
        model=selected_model(cfg) if plan.transcript else ''

        def recognize(track,output,index,total):
            check_cancel(app.stop_event)
            cmd=build_asr_command(track,output,cfg,python,device)
            env=utf8_child_env()
            # Engine scripts import shared modules from _internal; do not inherit
            # an unrelated PYTHONPATH or send a stored diarization token.
            env['PYTHONPATH']=str(CODE_DIR)
            env.pop('HF_TOKEN',None)
            apply_hint_environment(env,cfg)
            if hasattr(app,'resource_control_file'):
                env['TRANSCRIBER_RESOURCE_CONTROL']=str(app.resource_control_file)
            flags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name=='nt' else 0
            stage=f'パラレル音声 {index+1}/{total} · {track.speaker}'
            app.events.put(('engine-progress',EngineUpdate(stage,fraction=index/total)))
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
            finally:
                if hasattr(app,'cpu_limit'):
                    app.cpu_limit.close()
                with app.process_lock:
                    app.active_process=None

        def mix(tracks,destination):
            app.events.put(('engine-progress',EngineUpdate('同期Mix音声を生成中')))
            return mix_audio(tracks,destination,ffmpeg=ffmpeg,fmt=plan.mix_format,
                bitrate=plan.bitrate,channels=plan.channels,sample_rate=plan.sample_rate,
                cancel=app.stop_event,registry=app.processes)
        result=execute_parallel(plan,transcribe=recognize if plan.transcript else None,
            mix=mix if plan.mix else None,cancel=app.stop_event,report=report,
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
