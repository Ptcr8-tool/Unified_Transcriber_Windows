"""ASR-only worker for a file that represents exactly one participant."""
from __future__ import annotations
import argparse
from pathlib import Path
import tempfile
import sys

try:
    from .parallel_track_support import render_single_track, pcm_is_silent, DEFAULT_MAX_CHARS, DEFAULT_MAX_SECONDS
    from .worker_io import write_transcript_atomic, TranscriptRecovery, transcript_separator
except ImportError:
    from parallel_track_support import render_single_track, pcm_is_silent, DEFAULT_MAX_CHARS, DEFAULT_MAX_SECONDS
    from worker_io import write_transcript_atomic, TranscriptRecovery, transcript_separator

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--profile', required=True, choices=('openai-res','faster-res','faster-pya','qwen-res','qwen-pya'))
    parser.add_argument('--device', choices=('cpu','cuda'), required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--language', default='ja')
    parser.add_argument('--compute-type', default=None)
    parser.add_argument('--aligner', default='')
    parser.add_argument('--max-tokens', type=int, default=4096)
    parser.add_argument('--blank-lines', type=int, default=0)
    parser.add_argument('--max-chars', type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument('--max-seconds', type=float, default=DEFAULT_MAX_SECONDS)
    args = parser.parse_args(argv)
    source, output = args.input.resolve(), args.output.resolve()
    if not source.is_file() or source == output or output.exists():
        parser.error('Missing source or unsafe/existing output')
    separator = transcript_separator(args.blank_lines)
    recovery = TranscriptRecovery(output)
    last_saved = 0
    def partial(items):
        nonlocal last_saved
        if len(items) > last_saved:
            lines = render_single_track(items[last_saved:], group=False)
            if lines and recovery.append(separator.join(lines)):
                last_saved = len(items)
    try:
        if args.profile == 'openai-res':
            try:
                from .openai_resemblyzer import create_transcript
            except ImportError:
                from openai_resemblyzer import create_transcript
            lines = create_transcript(source, args.model, args.language, 1, 0.25, 1,
                device_choice=args.device, caption_max_chars=args.max_chars,
                caption_max_seconds=args.max_seconds, single_track=True)
        else:
            # Use the selected profile's own ASR environment; no token,
            # embedding model or pyannote pipeline is loaded.
            if args.profile.endswith('-pya'):
                try:
                    from . import pyannote_backend as backend
                except ImportError:
                    import pyannote_backend as backend
            else:
                try:
                    from . import segment_resemblyzer as backend
                except ImportError:
                    import segment_resemblyzer as backend
            with tempfile.TemporaryDirectory(prefix='parallel_asr_') as tmp:
                work = Path(tmp)
                wav = work/'audio.wav'
                backend.extract_audio(backend.check_ffmpeg(),source,wav)
                if pcm_is_silent(wav):
                    items = []
                elif args.profile.startswith('qwen'):
                    items = backend.transcribe_qwen_words(wav,args.model,args.aligner,
                        args.device,work/'chunks',args.max_tokens,on_progress=partial,
                        single_track=True)
                else:
                    items = backend.transcribe_whisper_words(wav,args.model,args.device,
                        args.compute_type,on_progress=partial,single_track=True)
                lines = render_single_track(items, max_chars=args.max_chars,
                                            max_seconds=args.max_seconds)
        write_transcript_atomic(output, separator.join(lines)+('\n' if lines else ''), overwrite=False)
        recovery.finalize()
        print(f'完了: {output} ({len(lines)} 発話)',flush=True)
        return 0
    except Exception as exc:
        recovery.record_error(exc)
        print(f'パラレル音声認識エラー: {exc}',file=sys.stderr,flush=True)
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
