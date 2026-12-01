"""Synchronized (not concatenated) audio tracks and chronological transcripts.

All input tracks are immutable. A new result directory is allocated per run so
previous outputs, even from the same folder, never become input or get replaced.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import csv
import hashlib
import io
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Callable, Sequence
import unicodedata
import uuid

from engines.parallel_track_support import timestamp_ms
from engines.worker_io import write_transcript_atomic
from media_tools import AUDIO_FORMATS, audio_codec_args, run_ffmpeg
from process_control import check_cancel
from transcript_tools import TRANSCRIPT_LINE, CSV_COLUMNS, encode_escaped_text

AUDIO_EXTENSIONS = frozenset(('.aac','.m4a','.mp3','.wav','.flac','.ogg',
                             '.opus','.wma','.aif','.aiff','.caf','.mka'))
MAX_TRACKS = 64
MAX_OFFSET_MS = 24 * 3600 * 1000
PREFIX = re.compile(r'^\d+[-_]\s*')

@dataclass(frozen=True)
class Track:
    path: Path
    speaker: str
    offset_ms: int = 0
    stream: int | None = None
    channel: int | None = None
    diarize: bool = False

    @property
    def source_label(self):
        return self.path.name if self.stream is None else f'{self.path.name} [stream {self.stream} CH{self.channel+1}]'

@dataclass(frozen=True)
class Utterance:
    time_ms: int
    speaker: str
    text: str
    source_file: str
    track_index: int
    sequence: int

@dataclass(frozen=True)
class ParallelPlan:
    source_dir: Path
    output_root: Path
    tracks: tuple[Track, ...]
    transcript: bool = True
    mix: bool = False
    transcript_mode: str = 'both'
    mix_format: str = 'm4a'
    bitrate: str = '192k'
    channels: int = 2
    sample_rate: int = 48000
    blank_lines: int = 0
    source_file: Path | None = None
    echo_reference: tuple[int,int] | None = None
    echo_target: tuple[int,int] | None = None
    echo_reduce: bool = False
    check_duplicates: bool = False

    @property
    def source_name(self):
        return self.source_file.stem if self.source_file is not None else self.source_dir.resolve().name

    def validate(self):
        source = self.source_dir.resolve()
        if not source.is_dir():
            raise ValueError('音声フォルダーが見つかりません。')
        if self.output_root.exists() and not self.output_root.is_dir():
            raise ValueError('出力先はフォルダーを指定してください。')
        if not 1 <= len(self.tracks) <= MAX_TRACKS:
            raise ValueError(f'対応する音声を1〜{MAX_TRACKS}件指定してください。')
        if not self.transcript and not self.mix:
            raise ValueError('文字起こしまたはMixを選択してください。')
        if self.transcript_mode not in ('txt','csv','both') or not 0 <= self.blank_lines <= 10:
            raise ValueError('文字起こし出力形式を確認してください。')
        if self.channels not in (1,2) or self.sample_rate not in (44100,48000):
            raise ValueError('Mixのチャンネル数・サンプルレートを確認してください。')
        if self.mix:
            audio_codec_args(self.mix_format,self.bitrate,self.channels,self.sample_rate)
        seen, speakers = set(), set()
        media = self.source_file.resolve() if self.source_file is not None else None
        if media is not None:
            from core import SUPPORTED_EXTENSIONS
            if (not media.is_file() or self.source_file.is_symlink() or media.parent != source or
                    media.suffix.lower() not in SUPPORTED_EXTENSIONS | AUDIO_EXTENSIONS):
                raise ValueError('入力の音声・動画ファイルを確認してください。')
        for t in self.tracks:
            if media is not None and any(other.diarize and other is not t and
                    t.speaker.casefold().startswith(other.speaker.casefold()+' / ') for other in self.tracks):
                raise ValueError('話者分離ラベルと重複する名前は使用できません。')
            path = t.path.resolve()
            if media is None:
                if (t.path.is_symlink() or path.parent != source or not path.is_file()
                        or path.suffix.lower() not in AUDIO_EXTENSIONS or
                        t.stream is not None or t.channel is not None or t.diarize):
                    raise ValueError(f'フォルダー直下の音声ファイルを指定してください: {t.path.name}')
                key = os.path.normcase(str(path))
            else:
                if (path != media or t.path.is_symlink() or type(t.stream) is not int
                        or not 0<=t.stream<10000 or type(t.channel) is not int or not 0<=t.channel<64
                        or type(t.diarize) is not bool):
                    raise ValueError('音声ストリーム・チャンネル番号が不正です。')
                key = (t.stream,t.channel)
            if key in seen:
                raise ValueError(f'同じ音声を複数回指定できません: {path.name}')
            seen.add(key)
            validate_speaker(t.speaker)
            if t.speaker.casefold() in speakers:
                raise ValueError(f'話者名が重複しています: {t.speaker}')
            speakers.add(t.speaker.casefold())
            if type(t.offset_ms) is not int or not 0 <= t.offset_ms <= MAX_OFFSET_MS:
                raise ValueError('開始オフセットは0〜86400秒の範囲で指定してください。')
        if type(self.echo_reduce) is not bool or type(self.check_duplicates) is not bool:
            raise ValueError('回り込み設定が不正です。')
        if self.echo_reduce or self.check_duplicates:
            by_key={(t.stream,t.channel):t for t in self.tracks}
            if (media is None or not self.transcript or
                    not all(isinstance(k,tuple) and len(k)==2 and
                            all(type(v) is int for v in k) for k in (self.echo_reference,self.echo_target)) or
                    self.echo_reference==self.echo_target or self.echo_reference not in by_key or
                    self.echo_target not in by_key or by_key[self.echo_target].diarize):
                raise ValueError('回り込み低減は、別々の認識対象チャンネルを参照・固定話者マイクとして指定してください。')
            if self.echo_reduce and by_key[self.echo_reference].offset_ms!=by_key[self.echo_target].offset_ms:
                raise ValueError('回り込み低減を使う場合は参照音とマイクの追加オフセットを揃えてください。')
        elif self.echo_reference is not None or self.echo_target is not None:
            raise ValueError('回り込みの参照・対象設定を確認してください。')

def validate_speaker(name: str):
    if (not isinstance(name,str) or not name.strip() or name != name.strip()
            or len(name) > 200 or ':' in name or any(unicodedata.category(c) == 'Cc' for c in name)):
        raise ValueError('話者名は200文字以内で、空白のみ・コロン・制御文字は使用できません。')

def parse_offset(value: str) -> int:
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite() or not 0 <= number <= Decimal(86400):
            raise ValueError
        return int((number * 1000).to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError('開始オフセットは0〜86400秒の数値を入力してください。') from None

def _natural_key(path: Path):
    prefix = re.match(r'^(\d+)[-_]',path.stem)
    return (0,int(prefix[1]),path.name.casefold(),path.name) if prefix else (1,0,path.name.casefold(),path.name)

def speaker_from_filename(path: Path, strip_prefix=True):
    name = PREFIX.sub('',path.stem,count=1) if strip_prefix else path.stem
    name = ''.join('_' if c == ':' or unicodedata.category(c) == 'Cc' else c for c in name).strip()[:180]
    return name or 'Speaker'

def scan_tracks(folder: Path, *, strip_prefix=True) -> tuple[Track,...]:
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise ValueError('音声フォルダーが見つかりません。')
    files = sorted((p for p in folder.iterdir() if not p.is_symlink()
                    and p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS),key=_natural_key)
    if not files:
        raise ValueError('フォルダー直下に対応する音声がありません。')
    if len(files) > MAX_TRACKS:
        raise ValueError(f'音声が{MAX_TRACKS}件を超えています。フォルダーを分けてください。')
    result, seen = [], set()
    for path in files:
        base = speaker_from_filename(path,strip_prefix)
        speaker = base
        suffix = 2
        while speaker.casefold() in seen:
            speaker = f'{base} ({suffix})'
            suffix += 1
        seen.add(speaker.casefold())
        result.append(Track(path,speaker))
    return tuple(result)

def read_track(path: Path, track: Track, track_index: int) -> list[Utterance]:
    """Empty successful output means no recognized speech, not a failed track."""
    output = []
    for sequence,line in enumerate(path.read_text(encoding='utf-8-sig').splitlines()):
        if not line.strip():
            continue
        m = TRANSCRIPT_LINE.fullmatch(line)
        if m is None:
            raise ValueError(f'認識結果の時刻付き発話行が不正です: {path.name} ({sequence+1}行)')
        hh,mm,ss = m['time'].replace(',','.').split(':')
        whole, _, frac = ss.partition('.')
        start = (int(hh)*3600+int(mm)*60+int(whole))*1000+int(frac.ljust(3,'0') or '0')
        start += track.offset_ms
        if start >= 100000*3600*1000:
            raise ValueError('タイムスタンプが対応範囲を超えています。')
        # Give independent diarization namespaces to each channel. Fixed
        # labels are never overwritten by a model-generated speaker number.
        speaker = f'{track.speaker} / {m["speaker"].strip()}' if track.diarize else track.speaker
        output.append(Utterance(start,speaker,m['text'],track.source_label,track_index,sequence))
    return output

def chronological(rows: Sequence[Utterance]) -> list[Utterance]:
    # Simultaneous utterances must survive; ties are ordered deterministically.
    return sorted(rows,key=lambda u:(u.time_ms,u.track_index,u.sequence))

def render_text(rows: Sequence[Utterance], *, blank_lines=0, header='', tracks=()) -> str:
    if not 0 <= blank_lines <= 10:
        raise ValueError('発話間の空行数が不正です。')
    channel_mode = any(t.stream is not None for t in tracks)
    mode = 'チャンネル別音声（固定話者／話者分離）' if channel_mode else 'パラレル音声（話者はファイル名）'
    prefix = f'# 文字起こし情報\n音声認識方式: {mode}\nエスケープ形式: backslash-v1\n'
    if header:
        prefix += '# ' + header + '\n'
    for t in tracks:
        safe_file=' '.join(t.source_label.splitlines())
        prefix += f'# {t.speaker} ← {safe_file} / offset={t.offset_ms/1000:.3f}s\n'
    prefix += '--- 文字起こし本文 ---\n\n'
    lines = [f'[{timestamp_ms(u.time_ms)}] {u.speaker}: {encode_escaped_text(u.text)}' for u in rows]
    return prefix + ('\n'*(blank_lines+1)).join(lines) + ('\n' if lines else '')

def render_csv(rows: Sequence[Utterance], *, model='', asr='', device='', when='') -> str:
    # Stable nine-column app CSV, with the original participant file explicitly
    # present in EVERY row so spreadsheets do not need metadata references.
    output=io.StringIO(newline='')
    writer=csv.DictWriter(output,fieldnames=CSV_COLUMNS,lineterminator='\r\n')
    writer.writeheader()
    for u in rows:
        writer.writerow({**dict.fromkeys(CSV_COLUMNS,''),
            'timestamp':timestamp_ms(u.time_ms),'speaker':u.speaker,'text':u.text,
            'source_file':u.source_file,'transcribed_at':when,
            'model':model,'asr':asr,'device':device})
    return output.getvalue()

def source_name_suffix(source_dir: Path, *, source_file: Path | None = None) -> str:
    """Use the input folder name or media stem; retain a stable digest if shortened."""
    original = source_file.stem if source_file is not None else source_dir.resolve().name
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',original).strip(' .') or 'audio'
    if len(label) > 80:
        digest = hashlib.sha256(original.encode('utf-8')).hexdigest()[:10]
        label = label[:69].rstrip(' .')+'_'+digest
    return label


def result_directory(plan: ParallelPlan) -> Path:
    root = plan.output_root.resolve()
    root.mkdir(parents=True,exist_ok=True)
    label = source_name_suffix(plan.source_dir,source_file=plan.source_file)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    for index in range(10000):
        folder = root / (f'{label}_parallel_{stamp}' + (f'_{index}' if index else ''))
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise RuntimeError('新しい出力フォルダーを確保できません。')

def mix_command(tracks: Sequence[Track], destination: Path, *, ffmpeg: str,
                fmt='m4a', bitrate='192k', channels=2, sample_rate=48000) -> list[str]:
    if not 1 <= len(tracks) <= MAX_TRACKS:
        raise ValueError('Mixのトラック数を確認してください。')
    if channels not in (1,2) or sample_rate not in (44100,48000):
        raise ValueError('Mixのチャンネル数・サンプルレートを確認してください。')
    codec = audio_codec_args(fmt,bitrate,channels,sample_rate)
    layout = 'mono' if channels==1 else 'stereo'
    command = [str(ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-n']
    filters, inputs = [], []
    for i,t in enumerate(tracks):
        if type(t.offset_ms) is not int or not 0 <= t.offset_ms <= MAX_OFFSET_MS:
            raise ValueError('開始オフセットが不正です。')
        command += ['-i',str(t.path)]
        # Decode on the same zero-based sample timeline as ASR. Keep all
        # internal/leading silence; a user-specified offset adds only silence.
        filters.append(f'[{i}:a:0]aresample={sample_rate},'
                       f'aformat=sample_fmts=fltp:channel_layouts={layout},'
                       f'asetpts=N/SR/TB,adelay={t.offset_ms}:all=1[a{i}]')
        inputs.append(f'[a{i}]')
    # Float summation plus latency-compensated peak limiting. Do not normalize
    # by the number of participants: quiet/short tracks must not attenuate the
    # others, and ending a short track must not change another track's gain.
    filters.append(''.join(inputs)+f'amix=inputs={len(tracks)}:duration=longest:'
                   'dropout_transition=0:normalize=0,'
                   'alimiter=limit=0.95:level=0:latency=1[mix]')
    command += ['-filter_complex',';'.join(filters),'-map','[mix]','-vn',*codec,str(destination)]
    if os.name=='nt' and len(subprocess.list2cmdline(command)) > 30000:
        raise ValueError('パスが長すぎます。音声フォルダーを短いパスへ移して再試行してください。')
    return command

def mix_audio(tracks: Sequence[Track], destination: Path, *, ffmpeg: str,
              fmt='m4a',bitrate='192k',channels=2,sample_rate=48000,
              cancel=None,registry=None,run=None) -> Path:
    destination = Path(destination)
    if destination.suffix.lower() != '.'+fmt or destination.exists():
        raise ValueError('Mixの出力形式が不正、または既存のファイルがあります。')
    if any(t.path.resolve()==destination.resolve() for t in tracks):
        raise ValueError('元の音声には上書きできません。')
    destination.parent.mkdir(parents=True,exist_ok=True)
    stage = destination.with_name(f'.{destination.stem}.{uuid.uuid4().hex}{destination.suffix}')
    try:
        check_cancel(cancel)
        command = mix_command(tracks,stage,ffmpeg=ffmpeg,fmt=fmt,bitrate=bitrate,
                              channels=channels,sample_rate=sample_rate)
        result = (run or run_ffmpeg)(command,cancel=cancel,registry=registry)
        check_cancel(cancel)
        if result.returncode or not stage.is_file() or not stage.stat().st_size:
            raise RuntimeError('Mix音声の生成に失敗しました: '+str(result.stderr or '')[-1200:])
        if os.name=='nt':
            os.rename(stage,destination)
        else:
            os.link(stage,destination)
        return destination
    finally:
        stage.unlink(missing_ok=True)

@dataclass(frozen=True)
class ParallelResult:
    folder: Path
    files: tuple[Path,...]
    rows: tuple[Utterance,...]
    status: str
    errors: tuple[str,...]

def execute_parallel(plan: ParallelPlan, *, transcribe: Callable | None = None,
                     mix: Callable | None = None, prepare_echo: Callable | None = None,
                     cancel=None, report=lambda _:None, model='', asr='', device='') -> ParallelResult:
    """Orchestrate independent outputs. Never report an incomplete merge as full.

    transcribe(track, path, index, count) writes a successful raw TXT (possibly
    empty); exceptions indicate actual failure. Individual successful outputs
    remain available after errors or cancellation.
    """
    plan.validate()
    if (plan.transcript and transcribe is None) or (plan.mix and mix is None) or (plan.echo_reduce and prepare_echo is None):
        raise ValueError('処理に必要な実行環境がありません。')
    check_cancel(cancel)
    folder = result_directory(plan)
    suffix = source_name_suffix(plan.source_dir,source_file=plan.source_file)
    manifest_path = folder/f'tracks_{suffix}.json'
    entries = [{'file':t.path.name,'speaker':t.speaker,'offset_ms':t.offset_ms,
                'stream':t.stream,'channel':t.channel,'diarize':t.diarize,
                'status':'pending' if plan.transcript else 'not_requested'} for t in plan.tracks]
    manifest = {'version':1,'source_folder':str(plan.source_dir.resolve()),
                'source_name':plan.source_name,'source_file':str(plan.source_file) if plan.source_file is not None else None,
                'output_name_suffix':suffix,
                'timeline':'decoded audio start + offset_ms','tracks':entries,
                'mix_status':'pending' if plan.mix else 'not_requested',
                'transcript_status':'pending' if plan.transcript else 'not_requested',
                'outputs':[],'errors':[],'model':model,'asr':asr,'device':device}
    files, errors, rows = [], [], []
    successful = 0
    cancelled = False
    def save_manifest():
        manifest['outputs'] = [p.relative_to(folder).as_posix() for p in files]
        manifest['errors'] = errors.copy()
        temp=folder/('.tracks.'+uuid.uuid4().hex+'.tmp')
        try:
            with temp.open('x',encoding='utf-8',newline='\n') as out:
                out.write(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp,manifest_path)
        finally:
            temp.unlink(missing_ok=True)
    def issue(message):
        errors.append(message)
        report(message)
    echo_status='not_requested'
    echo_target_index=None
    reference_index=None
    if plan.echo_reduce or plan.check_duplicates:
        keys=[(t.stream,t.channel) for t in plan.tracks]
        reference_index=keys.index(plan.echo_reference)
        echo_target_index=keys.index(plan.echo_target)
        manifest['echo']={'reference':plan.echo_reference,'target':plan.echo_target,
                          'reduction_status':'pending' if plan.echo_reduce else 'not_requested',
                          'review_status':'pending' if plan.check_duplicates else 'not_requested'}
    save_manifest()
    report(f'出力フォルダー: {folder}')
    if plan.echo_reduce:
        destination=folder/f'echo_reduced_{suffix}.wav'
        try:
            report('参照チャンネルを使ってマイクの回り込みを低減中…')
            stats=prepare_echo(plan.tracks[reference_index],plan.tracks[echo_target_index],destination)
            if not destination.is_file() or destination.is_symlink() or not isinstance(stats,dict):
                raise ValueError('低減済み音声を確認できません。')
            files.append(destination)
            echo_status='complete'
            manifest['echo'].update(audio=destination.name,stats=stats)
            report(f'回り込み低減済み音声: {destination}')
        except InterruptedError:
            cancelled=True
            echo_status='cancelled'
        except Exception as exc:
            echo_status='failed'
            issue(f'回り込み低減に失敗しました。対象マイクの認識は実行しません: {exc}')
        manifest['echo']['reduction_status']=echo_status
        save_manifest()
    if plan.mix and cancelled:
        manifest['mix_status']='cancelled'
    if plan.mix and not cancelled:
        dest = folder/f'mix_{suffix}.{plan.mix_format}'
        try:
            report('同期したMix音声を生成中…')
            mix(plan.tracks,dest)
            files.append(dest)
            manifest['mix_status']='complete'
            report(f'Mix音声: {dest}')
        except InterruptedError:
            manifest['mix_status']='cancelled'
            cancelled=True
        except Exception as exc:
            manifest['mix_status']='failed'
            issue(f'Mix音声の生成失敗: {exc}')
        save_manifest()
    if plan.transcript:
        track_folder=folder/f'tracks_{suffix}'
        track_folder.mkdir()
        for index,track in enumerate(plan.tracks):
            if cancelled or (cancel is not None and cancel.is_set()):
                cancelled=True
                break
            name=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',track.speaker).strip(' .')[:60] or 'speaker'
            raw=track_folder/f'{index+1:03d}-{name}.txt'
            try:
                if plan.echo_reduce and index==echo_target_index and echo_status!='complete':
                    raise ValueError('回り込み低減に失敗したため、原音での認識は自動実行しません。')
                report(f'文字起こし {index+1}/{len(plan.tracks)}: {track.speaker} / {track.path.name}')
                warning = transcribe(track,raw,index,len(plan.tracks))
                warning = warning if isinstance(warning,str) else ''
                # A completed child result remains recoverable even if Stop was
                # pressed just as it finished. The merged filename stays partial.
                track_rows=chronological(read_track(raw,track,index))
                write_transcript_atomic(raw,render_text(track_rows,
                    blank_lines=plan.blank_lines,tracks=(track,)))
                rows.extend(track_rows)
                if not warning:
                    successful+=1
                entries[index].update(status='partial' if warning else 'complete' if track_rows else 'no_speech',
                                      utterances=len(track_rows),transcript=raw.relative_to(folder).as_posix())
                files.append(raw)
                if warning:
                    issue(f'話者分離注意: {track.source_label}: {warning}')
            except InterruptedError:
                entries[index]['status']='cancelled'
                cancelled=True
                save_manifest()
                break
            except Exception as exc:
                entries[index]['status']='failed'
                if raw.is_file():
                    entries[index]['recovery']=raw.relative_to(folder).as_posix()
                issue(f'認識失敗: {track.path.name}: {exc}')
            save_manifest()
        cancelled=cancelled or bool(cancel is not None and cancel.is_set())
        rows=chronological(rows)
        complete=successful==len(plan.tracks) and not cancelled
        manifest['transcript_status']='complete' if complete else 'cancelled' if cancelled else 'partial' if successful or rows else 'failed'
        if successful or rows:
            stem='merged' if complete else 'merged_partial'
            message='' if complete else f'未完了: {successful}/{len(plan.tracks)} トラック完全完了（失敗・中断分は除外、話者分離の注意がある結果は保持）'
            when=datetime.now().isoformat(timespec='seconds')
            for fmt in ('txt','csv'):
                if plan.transcript_mode not in (fmt,'both'):
                    continue
                dest=folder/f'{stem}_{suffix}.{fmt}'
                try:
                    data=(render_text(rows,blank_lines=plan.blank_lines,header=message,tracks=plan.tracks)
                          if fmt=='txt' else render_csv(rows,model=model,asr=asr,device=device,when=when))
                    write_transcript_atomic(dest,data,overwrite=False)
                    files.append(dest)
                except Exception as exc:
                    manifest['transcript_status']='partial'
                    issue(f'{fmt.upper()}の保存失敗: {exc}')
            report(f'時系列Merge: {len(rows)}発話、{successful}/{len(plan.tracks)}トラック')
        if plan.check_duplicates:
            echo=manifest['echo']
            if cancelled:
                echo['review_status']='cancelled'
            elif any(entries[i]['status'] not in ('complete','partial','no_speech')
                     for i in (reference_index,echo_target_index)):
                echo['review_status']='unavailable'
            else:
                try:
                    from echo_review import duplicate_candidates, render_review
                    candidates=duplicate_candidates(rows,reference_index,echo_target_index,cancel=cancel)
                    review=folder/f'echo_review_{suffix}.csv'
                    write_transcript_atomic(review,render_review(candidates),overwrite=False)
                    files.append(review)
                    echo.update(review_status='complete',review=review.name,candidates=len(candidates))
                    report(f'回り込み重複候補: {len(candidates)}件（統合結果からは削除していません）')
                except InterruptedError:
                    echo['review_status']='cancelled'
                    cancelled=True
                except Exception as exc:
                    echo['review_status']='failed'
                    issue(f'重複候補一覧の保存に失敗しました: {exc}')
    if cancelled or (cancel is not None and cancel.is_set()):
        status='中止'
    elif errors:
        status='一部完了' if files else '失敗'
    else:
        status='完了'
    manifest['status']=status
    save_manifest()
    return ParallelResult(folder,tuple(files),tuple(rows),status,tuple(errors))
