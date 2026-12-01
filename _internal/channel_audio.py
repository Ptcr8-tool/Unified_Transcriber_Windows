"""Probe and extract explicit audio channels without downmixing the source.

Use ffprobe's absolute stream indices, not an assumed stereo layout. The
container timeline is the shared start: FFmpeg shifts by the input's start time
and resamples/pads timestamps to zero. Each extracted WAV remains aligned.
"""
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import wave

from media_tools import run_ffmpeg, hidden_flags
from process_control import run_cancellable, check_cancel

MAX_CHANNELS=64

@dataclass(frozen=True)
class AudioChannel:
    stream: int
    channel: int
    label: str
    layout: str
    sample_rate: int

def parse_audio_channels(data):
    if not isinstance(data,dict) or not isinstance(data.get('streams'),list):
        raise ValueError('音声ストリームの情報が不正です。')
    result=[]
    seen=set()
    for number,stream in enumerate(data['streams'],1):
        if not isinstance(stream,dict):
            raise ValueError('音声ストリームの情報が不正です。')
        try:
            index=stream['index']
            channels=stream['channels']
            rate=int(stream['sample_rate'])
            layout=str(stream.get('channel_layout',''))
            if (type(index) is not int or not 0<=index<10000 or index in seen
                    or type(channels) is not int or not 1<=channels<=MAX_CHANNELS
                    or not 1000<=rate<=768000):
                raise ValueError
        except (KeyError,TypeError,ValueError):
            raise ValueError('音声ストリームのチャンネル情報を確認できません。') from None
        seen.add(index)
        for c in range(channels):
            channel_name=('L','R')[c] if channels==2 else f'CH{c+1}'
            result.append(AudioChannel(index,c,f'音声 {number} / {channel_name} (#{index})',layout,rate))
            if len(result)>MAX_CHANNELS:
                raise ValueError(f'音声チャンネル数が{MAX_CHANNELS}を超えています。')
    if not result:
        raise ValueError('音声ストリームがありません。')
    return tuple(result)

def probe_audio_channels(source,ffprobe,*,cancel=None,registry=None):
    source=Path(source)
    if not source.is_file():
        raise ValueError('入力ファイルが見つかりません。')
    result=run_cancellable([str(ffprobe),'-v','error','-select_streams','a',
        '-show_entries','stream=index,channels,channel_layout,sample_rate','-of','json',str(source)],
        capture_output=True,text=True,encoding='utf-8',errors='replace',
        creationflags=hidden_flags(),timeout=20,cancel=cancel,registry=registry)
    if result.returncode:
        raise ValueError('音声チャンネルを確認できません。FFmpeg/FFprobeと入力形式を確認してください。')
    if len(result.stdout)>1024*1024:
        raise ValueError('音声チャンネル情報が大きすぎます。')
    return parse_audio_channels(json.loads(result.stdout))

def extract_channel(source,destination,stream,channel,*,ffmpeg,cancel=None,registry=None):
    source,destination=Path(source),Path(destination)
    if (not source.is_file() or destination.exists() or source.resolve()==destination.resolve()
            or destination.suffix.lower()!='.wav'):
        raise ValueError('チャンネル抽出の入出力を確認してください。')
    if type(stream) is not int or not 0<=stream<10000 or type(channel) is not int or not 0<=channel<MAX_CHANNELS:
        raise ValueError('ストリーム番号・チャンネル番号が不正です。')
    check_cancel(cancel)
    try:
        command=[str(ffmpeg),'-hide_banner','-loglevel','error','-nostdin','-n',
            '-copyts','-start_at_zero','-i',str(source),'-map',f'0:{stream}',
            '-vn','-sn','-dn','-af',f'pan=mono|c0=c{channel},aresample=16000:async=1:first_pts=0',
            '-c:a','pcm_s16le','-ac','1','-ar','16000',str(destination)]
        result=run_ffmpeg(command,cancel=cancel,registry=registry)
        check_cancel(cancel)
        if result.returncode or not destination.is_file():
            raise ValueError('チャンネル音声の抽出に失敗しました: '+str(result.stderr or '')[-1000:])
        with wave.open(str(destination),'rb') as wav:
            if wav.getnchannels()!=1 or wav.getframerate()!=16000 or not wav.getnframes():
                raise ValueError('抽出したモノラル音声を確認できません。')
        return destination
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
