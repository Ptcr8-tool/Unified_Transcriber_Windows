"""Review-only cross-channel text similarity. Never edit/delete transcript rows."""
from bisect import bisect_left, bisect_right
from collections import Counter
import csv
import io
import unicodedata
from engines.parallel_track_support import timestamp_ms


def normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFKC',text).casefold()
                   if unicodedata.category(c)[0] in 'LMN')


def grams(text):
    return Counter(text[i:i+3] for i in range(len(text)-2))


def duplicate_candidates(rows, reference_index, target_index, *, cancel=None):
    """Find related fixed-speaker text near the reference's timestamps.

    Match target trigrams against a small window of PC utterances to handle
    unequal grouping. A match is a review candidate, not proof of echo.
    """
    from process_control import check_cancel
    ref=sorted((u for u in rows if u.track_index==reference_index),key=lambda u:u.time_ms)
    times=[u.time_ms for u in ref]
    result=[]
    for target in rows:
        if target.track_index!=target_index:
            continue
        check_cancel(cancel)
        text=normalized(target.text)
        if len(text)<8 or len(text)>3000:
            continue
        needle=grams(text)
        lo=bisect_left(times,target.time_ms-12000)
        hi=bisect_right(times,target.time_ms+4000)
        # Bound work and report only the strongest neighboring row/window.
        nearby=ref[lo:min(hi,lo+100)]
        best=None
        for i,first in enumerate(nearby):
            joined=''
            for last in nearby[i:i+4]:
                joined+=last.text
                haystack=normalized(joined)
                if len(haystack)>6000:
                    break
                overlap=sum((needle & grams(haystack)).values())
                coverage=overlap/max(1,sum(needle.values()))
                if overlap>=6 and coverage>=.70:
                    key=(coverage,-abs(first.time_ms-target.time_ms),-len(joined))
                    if best is None or key>best[0]:
                        best=(key,first,joined)
        if best is not None:
            key,first,joined=best
            result.append((target,first,joined,key[0]))
    return result


def render_review(candidates):
    # Avoid formula interpretation in a spreadsheet; the primary transcript
    # retains its original text exactly.
    def safe(value):
        s=str(value)
        return "'"+s if s.lstrip().startswith(('=','+','-','@')) else s
    out=io.StringIO(newline='')
    writer=csv.writer(out,lineterminator='\r\n')
    writer.writerow(('mic_timestamp','mic_speaker','mic_text','reference_timestamp',
                     'reference_speaker','reference_text','trigram_coverage','review'))
    for target,ref,joined,score in candidates:
        writer.writerow((timestamp_ms(target.time_ms),safe(target.speaker),safe(target.text),
                         timestamp_ms(ref.time_ms),safe(ref.speaker),safe(joined),
                         f'{score:.3f}','要確認（削除していません）'))
    return out.getvalue()
