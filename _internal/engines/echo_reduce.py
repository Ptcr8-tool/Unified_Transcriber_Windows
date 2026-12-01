"""Conservative offline reference-channel echo reduction; no voice model."""
import argparse
import json
from pathlib import Path
import wave
import numpy as np

RATE = 48000
BLOCK = 6 * RATE
OVERLAP = RATE
MAX_DELAY = RATE // 4
FFT = 8192
HOP = 2048
MIN_CORR = 0.14


def read_at(wav, start, size):
    out = np.zeros(size, dtype=np.float64)
    lo = max(0, start)
    hi = min(wav.getnframes(), start + size)
    if hi > lo:
        wav.setpos(lo)
        out[lo-start:hi-start] = np.frombuffer(wav.readframes(hi-lo), dtype='<i2') / 32768.
    return out


def estimate_delay(reference, mic):
    # Search +/-250 ms on averaged 8 kHz audio. Normalized correlation,
    # DC removal and mild pre-emphasis reduce sensitivity to gain and hum.
    n = len(mic)//6
    if n < 2000:
        return 0, 0.
    x = reference[:(n+2*MAX_DELAY//6)*6].reshape(-1,6).mean(axis=1)
    y = mic[:n*6].reshape(-1,6).mean(axis=1)
    x = x - np.r_[x[0], x[:-1]]*.6
    y = y - np.r_[y[0], y[:-1]]*.6
    y -= y.mean()
    yy = float(y@y)
    if yy < n*1e-8 or np.max(np.abs(x)) < .001:
        return 0, 0.
    fftsize = 1 << (len(x)+n-2).bit_length()
    corr = np.fft.irfft(np.fft.rfft(x,fftsize)*np.conj(np.fft.rfft(y,fftsize)),fftsize)[:len(x)-n+1]
    sx = np.r_[0., np.cumsum(x)]
    sx2 = np.r_[0., np.cumsum(x*x)]
    power = sx2[n:]-sx2[:-n]-(sx[n:]-sx[:-n])**2/n
    score = np.abs(corr)/np.sqrt(np.maximum(power*yy, 1e-20))
    score[power < n*1e-8] = 0
    best = int(np.argmax(score))
    return MAX_DELAY-best*6, min(1.,float(score[best]))


def estimate_filter(x, y):
    xx = np.sum(abs(x)**2, axis=0)
    yy = np.sum(abs(y)**2, axis=0)
    cross = np.sum(y*np.conj(x), axis=0)
    coherence = abs(cross)**2/np.maximum(xx*yy,1e-18)
    # Suppress low-coherence fits and bound the transfer gain.
    h = cross/(xx + max(float(np.max(xx))*1e-6,1e-12))
    h *= np.clip((coherence-.10)/.35,0,1)
    h *= np.minimum(1., 4./np.maximum(abs(h),1e-12))
    return h


def reduce_block(reference, mic):
    delay, corr = estimate_delay(reference,mic)
    if corr < MIN_CORR or len(mic)<FFT:
        return mic.copy(), delay, corr, False
    start = MAX_DELAY-delay
    aligned = reference[start:start+len(mic)]
    # Centered STFT with overlap-add; microphone samples are never re-timed.
    pad = FFT//2
    tail = (-len(mic))%HOP
    x = np.pad(aligned,(pad,pad+tail))
    y = np.pad(mic,(pad,pad+tail))
    win = np.sqrt(np.hanning(FFT))
    frames = lambda a: np.fft.rfft(np.lib.stride_tricks.sliding_window_view(a,FFT)[::HOP]*win,axis=1)
    X,Y = frames(x),frames(y)
    # Fit on alternating groups of frames, test on the other groups.
    group = (np.arange(len(X))//8)%2 == 0
    if min(group.sum(),(~group).sum())<4:
        return mic.copy(), delay, corr, False
    for train in (group,~group):
        pred=X[~train]*estimate_filter(X[train],Y[train])
        before=float(np.sum(abs(Y[~train])**2))
        after=float(np.sum(abs(Y[~train]-pred)**2))
        if before <= 0 or after >= before*.985:
            return mic.copy(), delay, corr, False
    P = X*estimate_filter(X,Y)
    # Conservative subtraction, not hard muting, gain normalization or
    # deletion of segments. The reference itself is never altered.
    energy=np.sum(abs(P)**2,axis=1)
    agreement=np.real(np.sum(Y*np.conj(P),axis=1))
    amount=np.clip(agreement/np.maximum(energy,1e-15),0.,1.)*.95
    estimates=np.fft.irfft(P*amount[:,None],FFT,axis=1)*win
    echo=np.zeros(len(y)); weight=np.zeros(len(y))
    for i,part in enumerate(estimates):
        j=i*HOP
        echo[j:j+FFT]+=part
        weight[j:j+FFT]+=win*win
    echo=echo[pad:pad+len(mic)]/np.maximum(weight[pad:pad+len(mic)],1e-12)
    return mic-echo,delay,corr,True


def reduce_wav(reference, target, output, progress=lambda *_:None, check=lambda:None):
    reference,target,output=map(Path,(reference,target,output))
    if output.exists() or output.resolve() in (target.resolve(),reference.resolve()) or reference.resolve()==target.resolve():
        raise ValueError('Distinct new output and two inputs required')
    created=False
    count=applied=0
    sum_before=sum_after=0.
    delay_min=delay_max=None
    try:
        with wave.open(str(reference),'rb') as ref, wave.open(str(target),'rb') as mic:
            for source in (ref,mic):
                if (source.getnchannels(),source.getsampwidth(),source.getframerate(),source.getcomptype())!=(1,2,RATE,'NONE'):
                    raise ValueError('Expected mono 48kHz PCM16 WAV')
            length=mic.getnframes()
            if length<=0: raise ValueError('Empty microphone audio')
            with output.open('xb') as raw:
                created=True
                with wave.open(raw,'wb') as out:
                    out.setparams((1,2,RATE,0,'NONE','not compressed'))
                    start=0; previous=None
                    while start<length:
                        check()
                        n=min(BLOCK,length-start)
                        original=read_at(mic,start,n)
                        x=read_at(ref,start-MAX_DELAY,n+2*MAX_DELAY)
                        reduced,delay,corr,used=reduce_block(x,original)
                        count+=1
                        if used:
                            applied+=1
                            delay_ms=delay/RATE*1000.
                            delay_min=delay_ms if delay_min is None else min(delay_min,delay_ms)
                            delay_max=delay_ms if delay_max is None else max(delay_max,delay_ms)
                        final=start+n==length
                        if previous is not None:
                            k=min(len(previous),len(reduced))
                            ramp=np.linspace(0,1,k,endpoint=True)
                            reduced[:k]=previous[:k]*(1-ramp)+reduced[:k]*ramp
                        emit=n if final else n-OVERLAP
                        previous=reduced[emit:].copy() if not final else None
                        actual=np.clip(np.rint(reduced[:emit]*32768),-32768,32767).astype('<i2')
                        out.writeframesraw(actual.tobytes())
                        sum_before+=float(original[:emit]@original[:emit])
                        values=actual.astype(np.float64)/32768.
                        sum_after+=float(values@values)
                        start+=emit
                        progress(start,length)
                    check()
        return dict(version=1,frames=length,sample_rate=RATE,blocks=count,applied_blocks=applied,
                    delay_min_ms=round(delay_min,2) if delay_min is not None else None,
                    delay_max_ms=round(delay_max,2) if delay_max is not None else None,
                    rms_change_db=round(float(10*np.log10(max(sum_after,1e-20)/max(sum_before,1e-20))),2))
    except BaseException:
        if created: output.unlink(missing_ok=True)
        raise


def main():
    p=argparse.ArgumentParser()
    p.add_argument('reference');p.add_argument('target');p.add_argument('output')
    p.add_argument('--report',required=True)
    args=p.parse_args()
    result=reduce_wav(args.reference,args.target,args.output,
                      progress=lambda n,total:print(f'ECHO_PROGRESS {n} {total}',flush=True))
    with open(args.report,'x',encoding='utf-8') as f:
        json.dump(result,f,ensure_ascii=False,allow_nan=False)


if __name__=='__main__':
    main()
