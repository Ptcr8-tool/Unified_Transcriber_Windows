"""Folder import for synchronized participant tracks, independent of concatenation."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import ttk, filedialog

from core import BY_ID, default_directory, SUPPORTED_EXTENSIONS
from media_tools import AUDIO_FORMATS, BITRATES, media_binary
from channel_audio import probe_audio_channels
from parallel_audio import ParallelPlan, Track, AUDIO_EXTENSIONS, scan_tracks, speaker_from_filename, parse_offset
from parallel_job import selected_model, start_parallel
from studio_ui import scrollable_body, theme_widgets
from studio_workflow import open_folder
from ui_icons import IconButton

class ParallelAudioDialog:
    def __init__(self,app):
        from unified_gui import modal
        self.app=app
        self.en=app.config.ui_language=='en'
        self.win=modal(app.root,self.tr('パラレル音声の文字起こし・ミックス','Parallel audio transcription & mix'),980)
        self.win.geometry('980x760')
        self.source=tk.StringVar(self.win,'')
        root=Path(app.config.output_dir.strip()) if app.config.output_dir.strip() else default_directory('transcriptions',app.config)
        self.output=tk.StringVar(self.win,str(root))
        self.strip_prefix=tk.BooleanVar(self.win,True)
        self.make_text=tk.BooleanVar(self.win,True)
        self.make_mix=tk.BooleanVar(self.win,True)
        self.text_format=tk.StringVar(self.win,'TXT + CSV')
        self.mix_format=tk.StringVar(self.win,'m4a')
        self.bitrate=tk.StringVar(self.win,'192k')
        self.channels=tk.StringVar(self.win,'2')
        self.sample_rate=tk.StringVar(self.win,'48000')
        self.count=tk.StringVar(self.win,self.tr('フォルダーを選択してください。','Choose an audio folder.'))
        self.folder=None
        self.source_file=None
        self.entries=[]
        self.channel_tracks=()
        self.channel_labels={}
        self.channel_modes=[]
        self.echo_reduce=tk.BooleanVar(self.win,False)
        self.check_duplicates=tk.BooleanVar(self.win,False)
        self.echo_reference=tk.StringVar(self.win,'')
        self.echo_target=tk.StringVar(self.win,'')
        self.mode_options={self.tr('名前固定','Fixed speaker'):'fixed',
                           self.tr('話者分離','Diarize'):'diarize',
                           self.tr('除外','Exclude'):'exclude'}
        body,footer=scrollable_body(self.win,padding=(18,14))
        ttk.Label(body,text=self.tr('話者別に同期された音声ファイルを1つのタイムラインへ',
                  'Combine synchronized participant tracks on a common timeline'),
                  style='Section.TLabel',wraplength=850).pack(anchor='w')
        ttk.Label(body,text=self.tr(
            'Craigのparallel出力など、開始時点が同期した音声が対象です。連結ではなく同時再生でMixを作り、個別に認識した発話を時刻順で統合します。音声のない時間や途中参加・退出を詰めません。',
            'For time-aligned recordings such as Craig parallel exports. Mix tracks simultaneously and merge independently recognized utterances by timestamp. Silence and late joins are not removed.'),
            wraplength=850).pack(anchor='w',pady=(3,10))
        ttk.Label(body,text=self.tr('入力元','Input')).pack(anchor='w',pady=(6,3))
        row=ttk.Frame(body);row.pack(fill='x')
        ttk.Entry(row,textvariable=self.source,state='readonly').pack(side='left',fill='x',expand=True)
        IconButton(row,text=self.tr('フォルダー…','Folder…'),command=self.browse_source).pack(side='left',padx=(7,0))
        IconButton(row,text=self.tr('個別の音声・動画ファイル…','Audio/video file…'),command=self.browse_media).pack(side='left',padx=(7,0))
        ttk.Label(body,text=self.tr('個別ファイルは全音声ストリームとチャンネルを検出。L/R・4chモノラルなどを個別に固定話者／話者分離／除外へ設定できます。',
                                    'Individual files: detect all audio streams and channels. Choose fixed speaker, diarization, or exclusion per channel.'),
                  wraplength=850).pack(anchor='w',pady=(4,5))
        names=ttk.Frame(body);names.pack(fill='x',pady=(8,3))
        ttk.Checkbutton(names,text=self.tr('先頭の連番を話者名から除く','Strip leading track numbers'),
                        variable=self.strip_prefix).pack(side='left')
        IconButton(names,text=self.tr('話者名をファイル名から再設定','Reset speaker names from filenames'),
                   command=self.reset_names).pack(side='left',padx=8)
        ttk.Label(names,textvariable=self.count).pack(side='right')
        ttk.Label(body,text=self.tr('各話者名は直接編集できます。オフセットは先頭を遅らせる秒数（0 = 同期済み、最大86400秒）です。',
                   'Edit each speaker name directly. Offset is a nonnegative start delay in seconds (0 = already synchronized, max 86400).'),
                  wraplength=850).pack(anchor='w',pady=(2,6))
        self.track_table=ttk.Frame(body)
        self.track_table.pack(fill='x')
        self.track_table.columnconfigure(0,weight=2)
        self.track_table.columnconfigure(1,weight=2)
        for col,label in enumerate((self.tr('音声ファイル','Audio file'),self.tr('話者名','Speaker'),
                                   self.tr('オフセット（秒）','Offset (s)'))):
            ttk.Label(self.track_table,text=label,style='Small.TLabel').grid(row=0,column=col,sticky='w',padx=4,pady=4)
        self.mode_header=ttk.Label(self.track_table,text=self.tr('認識方法','Recognition'),style='Small.TLabel')
        self.channel_hint=ttk.Label(body,text=self.tr(
            'L/RプリセットはLをPC音・話者分離、Rをマイク・固定話者とします。普通のステレオを誤認しないよう内容を確認してください。PC音がマイクへ回り込む場合は、下の回り込み対策を利用できます。',
            'L/R preset: left PC playback (diarize), right mic (fixed speaker). Confirm the actual channel assignment. If PC playback leaks into the microphone, use the optional echo reduction below.'),
            wraplength=850)
        self.channel_hint.pack_forget()
        self.echo_panel=ttk.LabelFrame(body,text=self.tr('PC音の回り込み対策（任意）','Reference echo reduction (optional)'),padding=10)
        self.echo_check=ttk.Checkbutton(self.echo_panel,
            text=self.tr('認識前にマイクへの回り込みを低減し、処理済みWAVを保存','Reduce reference leakage before ASR and save processed WAV'),
            variable=self.echo_reduce,command=self.sync_options)
        self.echo_check.grid(row=0,column=0,columnspan=2,sticky='w',pady=3)
        self.review_check=ttk.Checkbutton(self.echo_panel,
            text=self.tr('認識後に重複候補CSVを保存（発話は削除しない）','Save possible duplicate utterances (never delete text)'),
            variable=self.check_duplicates,command=self.sync_options)
        self.review_check.grid(row=1,column=0,columnspan=2,sticky='w',pady=3)
        ttk.Label(self.echo_panel,text=self.tr('参照音（PC等）','Reference (PC audio)')).grid(row=2,column=0,sticky='w',pady=4)
        self.echo_ref_combo=ttk.Combobox(self.echo_panel,textvariable=self.echo_reference,state='readonly',width=35)
        self.echo_ref_combo.grid(row=2,column=1,sticky='ew',padx=8)
        self.echo_ref_combo.bind('<<ComboboxSelected>>',lambda _e:self.sync_options())
        ttk.Label(self.echo_panel,text=self.tr('低減対象（固定話者マイク）','Target (fixed speaker microphone)')).grid(row=3,column=0,sticky='w',pady=4)
        self.echo_target_combo=ttk.Combobox(self.echo_panel,textvariable=self.echo_target,state='readonly',width=35)
        self.echo_target_combo.grid(row=3,column=1,sticky='ew',padx=8)
        self.echo_panel.columnconfigure(1,weight=1)
        ttk.Label(self.echo_panel,text=self.tr(
            '実験的なオフライン処理です。参照音と共通する遅延・反響を推定し、相関の弱い区間は処理しません。本人の声への影響や残留エコーは試聴で確認してください。元音声・通常Mixは変更しません。両方のチャンネルを認識対象にしてください。',
            'Experimental offline processing. Low-confidence blocks are retained; verify the result by listening. Originals and normal mix are unchanged. Keep both channels selected for transcription.'),
            wraplength=820).grid(row=4,column=0,columnspan=2,sticky='w',pady=(6,0))
        self.render_tracks(())
        self.path_row(body,self.tr('出力先（新しい結果フォルダーを作成）','Output root (a new result folder is created)'),
                      self.output,self.browse_output)
        settings=ttk.LabelFrame(body,text=self.tr('処理と出力','Processing & output'),padding=(10,8))
        settings.pack(fill='x',pady=(12,6))
        ttk.Checkbutton(settings,text=self.tr('話者別に文字起こしし、時系列Merge','Transcribe each speaker and merge chronologically'),
                        variable=self.make_text,command=self.sync_options).grid(row=0,column=0,columnspan=4,sticky='w',pady=3)
        ttk.Label(settings,text=self.tr('選択中の認識モデル','Selected ASR model')).grid(row=1,column=0,sticky='w',pady=3)
        ttk.Label(settings,text=selected_model(app.config),wraplength=370).grid(row=1,column=1,columnspan=3,sticky='w',padx=7)
        ttk.Label(settings,text=self.tr('文字起こし形式','Transcript format')).grid(row=2,column=0,sticky='w',pady=4)
        self.text_combo=ttk.Combobox(settings,textvariable=self.text_format,
                    values=('TXT','CSV','TXT + CSV'),state='readonly',width=14)
        self.text_combo.grid(row=2,column=1,sticky='w',padx=7)
        ttk.Checkbutton(settings,text=self.tr('同期Mix音声を生成（音割れ抑制）','Generate synchronized audio mix (peak limiting)'),
                        variable=self.make_mix,command=self.sync_options).grid(row=3,column=0,columnspan=4,sticky='w',pady=(10,3))
        self.mix_controls=[]
        for row,label,var,values in (
            (4,self.tr('音声形式','Format'),self.mix_format,AUDIO_FORMATS),
            (5,self.tr('ビットレート（MP3/M4A）','Bitrate (MP3/M4A)'),self.bitrate,BITRATES),
            (6,self.tr('チャンネル（1=モノラル、2=ステレオ）','Channels (1=mono, 2=stereo)'),self.channels,('1','2')),
            (7,self.tr('サンプルレート（Hz）','Sample rate (Hz)'),self.sample_rate,('44100','48000'))):
            ttk.Label(settings,text=label).grid(row=row,column=0,sticky='w',pady=3)
            combo=ttk.Combobox(settings,textvariable=var,values=values,state='readonly',width=14)
            combo.grid(row=row,column=1,sticky='w',padx=7)
            self.mix_controls.append(combo)
        ttk.Label(body,text=self.tr(
            '結果: merged_<入力名>.txt / .csv、mix_<入力名>、tracks_<入力名> フォルダー・JSON。未完了時は merged_partial_<元フォルダー名> を出力します。通常の発話は細切れを抑える目安（80文字・10秒）でまとめ、字幕向け分割を有効にしている場合はその設定を優先します。元音声・途中結果を保持します。既存のMixは取り込み前に除いてください。',
            'Outputs: merged_<input name>.txt / .csv, mix_<input name>, and tracks_<input name> directory / JSON. Incomplete results use merged_partial_<source folder>. Default utterance grouping targets 80 characters / 10 seconds; explicit caption settings take priority. Originals and recovery files are retained. Remove any existing mix before importing.'),
            wraplength=850).pack(anchor='w',pady=(5,4))
        IconButton(footer,text=self.tr('キャンセル','Cancel'),command=self.win.destroy).pack(side='right',padx=(8,0))
        self.go=IconButton(footer,text=self.tr('処理を開始','Start processing'),style='Primary.TButton',command=self.start)
        self.go.pack(side='right')
        last=getattr(app,'parallel_last_output',None)
        if last and Path(last).is_dir():
            IconButton(footer,text=self.tr('前回の出力先を開く','Open previous results'),command=self.open_last).pack(side='left')
        self.sync_options()
        theme_widgets(self.win)

    def tr(self,ja,en):
        return en if self.en else ja

    def path_row(self,parent,label,var,command,readonly=False):
        ttk.Label(parent,text=label).pack(anchor='w',pady=(6,3))
        row=ttk.Frame(parent);row.pack(fill='x')
        ttk.Entry(row,textvariable=var,state='readonly' if readonly else 'normal').pack(side='left',fill='x',expand=True)
        IconButton(row,text=self.tr('参照…','Browse…'),command=command).pack(side='left',padx=(7,0))

    def browse_source(self):
        chosen=filedialog.askdirectory(parent=self.win,initialdir=str(self.folder or Path.home()))
        if chosen:
            self.load_folder(Path(chosen))

    def load_folder(self,folder):
        from unified_gui import show_error
        try:
            folder=Path(folder).resolve()
            tracks=scan_tracks(folder,strip_prefix=self.strip_prefix.get())
        except (ValueError,OSError) as exc:
            show_error(self.win,str(exc))
            return False
        self.folder=folder
        self.source_file=None
        self.channel_labels={}
        self.channel_hint.pack_forget()
        self.echo_panel.pack_forget()
        self.echo_reduce.set(False)
        self.check_duplicates.set(False)
        self.echo_reference.set('')
        self.echo_target.set('')
        self.make_mix.set(True)
        self.source.set(str(folder))
        if self.app.config.output_same_as_input:
            self.output.set(str(folder))
        self.render_tracks(tracks)
        return True

    def browse_media(self):
        chosen=filedialog.askopenfilename(parent=self.win,initialdir=str(self.folder or Path.home()),
            filetypes=[(self.tr('音声・動画','Audio/video'),' '.join('*'+x for x in sorted(SUPPORTED_EXTENSIONS | AUDIO_EXTENSIONS))),
                       ('FLAC','*.flac'),(self.tr('すべて','All files'),'*.*')])
        if chosen:
            self.load_media(Path(chosen))

    def load_media(self,source,channels=None):
        from unified_gui import show_error
        try:
            source=Path(source).resolve()
            if not source.is_file() or source.suffix.lower() not in SUPPORTED_EXTENSIONS | AUDIO_EXTENSIONS:
                raise ValueError('対応する音声・動画ファイルを選択してください。')
            if channels is None:
                ffprobe=media_binary('ffprobe')
                if not ffprobe:
                    raise ValueError('音声チャンネルの検出にはFFprobeが必要です。録音・録画のセットアップを実行してください。')
                self.count.set(self.tr('チャンネルを検出中…','Detecting channels…'))
                self.win.update_idletasks()
                channels=probe_audio_channels(source,ffprobe)
            if not channels:
                raise ValueError('音声チャンネルが見つかりません。')
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            self.count.set(self.tr('検出失敗','Detection failed'))
            show_error(self.win,str(exc))
            return False
        self.folder=source.parent
        self.source_file=source
        self.source.set(str(source))
        if self.app.config.output_same_as_input:
            self.output.set(str(source.parent))
        self.channel_labels={(c.stream,c.channel):c.label for c in channels}
        stereo=(len(channels)==2 and channels[0].stream==channels[1].stream
                and [c.channel for c in channels]==[0,1])
        tracks=[]
        for index,c in enumerate(channels):
            name=(self.tr('PC','PC') if index==0 else self.app.config.self_speaker_name) if stereo else f'CH{index+1}'
            tracks.append(Track(source,name,0,c.stream,c.channel,not stereo or index==0))
        # Individual-file imports are explicit; do not assume every stereo
        # file really contains a PC/mic split. All choices remain editable.
        self.channel_hint.pack(after=self.track_table,anchor='w',pady=(6,4))
        self.echo_panel.pack(after=self.channel_hint,fill='x',pady=(4,8))
        self.echo_reduce.set(False)
        self.check_duplicates.set(False)
        self.echo_reference.set('')
        self.echo_target.set('')
        self.render_tracks(tuple(tracks))
        self.check_duplicates.set(stereo)
        self.make_mix.set(False)
        self.sync_options()
        return True

    def render_tracks(self,tracks):
        for widget in self.track_table.winfo_children():
            if int(widget.grid_info().get('row',0))>0:
                widget.destroy()
        self.entries=[]
        self.channel_modes=[]
        self.channel_tracks=tuple(tracks)
        if self.source_file is not None:
            self.mode_header.grid(row=0,column=3,sticky='w',padx=4,pady=4)
        else:
            self.mode_header.grid_remove()
        for index,t in enumerate(tracks,1):
            speaker=tk.StringVar(self.win,t.speaker)
            offset=tk.StringVar(self.win,f'{t.offset_ms/1000:g}')
            label=self.channel_labels.get((t.stream,t.channel),t.path.name) if self.source_file else t.path.name
            ttk.Label(self.track_table,text=label,wraplength=330).grid(row=index,column=0,sticky='w',padx=4,pady=3)
            ttk.Entry(self.track_table,textvariable=speaker,width=35).grid(row=index,column=1,sticky='ew',padx=4,pady=3)
            ttk.Entry(self.track_table,textvariable=offset,width=12).grid(row=index,column=2,sticky='w',padx=4,pady=3)
            self.entries.append((t.path,speaker,offset))
            if self.source_file is not None:
                mode=tk.StringVar(self.win,next(k for k,v in self.mode_options.items() if v==('diarize' if t.diarize else 'fixed')))
                choice=ttk.Combobox(self.track_table,textvariable=mode,
                    values=tuple(self.mode_options),state='readonly',width=14)
                choice.grid(row=index,column=3,sticky='w',padx=4,pady=3)
                choice.bind('<<ComboboxSelected>>',lambda _e:self.sync_options())
                self.channel_modes.append(mode)
        if tracks:
            self.count.set(f'{len(tracks)} '+self.tr('トラック','tracks'))
        if hasattr(self,'go'):
            self.sync_options()

    def reset_names(self):
        # Explicit reset rather than destroying manually edited labels whenever
        # a checkbox is changed. Offsets are kept.
        if not self.entries:
            return
        if self.source_file is not None:
            for (_,label,_),track in zip(self.entries,self.channel_tracks):
                label.set(track.speaker)
            return
        seen=set()
        for path,var,_ in self.entries:
            base=speaker_from_filename(path,self.strip_prefix.get())
            name=base
            n=2
            while name.casefold() in seen:
                name=f'{base} ({n})';n+=1
            seen.add(name.casefold())
            var.set(name)

    def browse_output(self):
        chosen=filedialog.askdirectory(parent=self.win,initialdir=self.output.get() or str(Path.home()))
        if chosen:self.output.set(chosen)

    def sync_echo_options(self):
        if self.source_file is None:
            return
        selected=[(self.channel_labels[(t.stream,t.channel)],self.mode_options.get(mode.get()))
                  for t,mode in zip(self.channel_tracks,self.channel_modes)
                  if self.mode_options.get(mode.get())!='exclude']
        fixed=[label for label,mode in selected if mode=='fixed']
        references=[label for label,_ in selected if any(target!=label for target in fixed)]
        if self.echo_reference.get() not in references:
            if self.echo_reference.get():
                self.echo_reduce.set(False);self.check_duplicates.set(False)
            self.echo_reference.set(references[0] if references else '')
        targets=[label for label in fixed if label!=self.echo_reference.get()]
        if self.echo_target.get() not in targets:
            if self.echo_target.get():
                self.echo_reduce.set(False);self.check_duplicates.set(False)
            self.echo_target.set(targets[0] if targets else '')
        valid=bool(references and targets)
        if not valid:
            self.echo_reduce.set(False);self.check_duplicates.set(False)
        enabled=valid and self.make_text.get()
        self.echo_check.configure(state='normal' if enabled else 'disabled')
        self.review_check.configure(state='normal' if enabled else 'disabled')
        self.echo_ref_combo.configure(values=references,state='readonly' if enabled else 'disabled')
        self.echo_target_combo.configure(values=targets,state='readonly' if enabled else 'disabled')

    def sync_options(self):
        self.sync_echo_options()
        self.text_combo.configure(state='readonly' if self.make_text.get() else 'disabled')
        for combo in self.mix_controls:
            combo.configure(state='readonly' if self.make_mix.get() else 'disabled')
        selected=bool(self.entries) if self.source_file is None else any(self.mode_options.get(v.get())!='exclude' for v in self.channel_modes)
        self.go.configure(state='normal' if selected and (self.make_text.get() or self.make_mix.get()) else 'disabled')

    def collect_plan(self):
        if self.folder is None or not self.output.get().strip():
            raise ValueError('音声フォルダーと出力先を指定してください。')
        if self.source_file is None:
            tracks=tuple(Track(path,speaker.get().strip(),parse_offset(offset.get())) for path,speaker,offset in self.entries)
        else:
            tracks=tuple(replace(track,speaker=speaker.get().strip(),offset_ms=parse_offset(offset.get()),
                         diarize=self.mode_options[mode.get()]=='diarize')
                         for (_,speaker,offset),track,mode in zip(self.entries,self.channel_tracks,self.channel_modes)
                         if self.mode_options[mode.get()]!='exclude')
        reduce=bool(self.source_file is not None and self.make_text.get() and self.echo_reduce.get())
        review=bool(self.source_file is not None and self.make_text.get() and self.check_duplicates.get())
        reference=target=None
        if reduce or review:
            by_label={label:key for key,label in self.channel_labels.items()}
            reference=by_label.get(self.echo_reference.get())
            target=by_label.get(self.echo_target.get())
        plan=ParallelPlan(self.folder,Path(self.output.get().strip()).expanduser(),tracks,
            transcript=self.make_text.get(),mix=self.make_mix.get(),
            transcript_mode={'TXT':'txt','CSV':'csv','TXT + CSV':'both'}[self.text_format.get()],
            mix_format=self.mix_format.get(),bitrate=self.bitrate.get(),
            channels=int(self.channels.get()),sample_rate=int(self.sample_rate.get()),
            blank_lines=self.app.config.txt_blank_lines,source_file=self.source_file,
            echo_reference=reference,echo_target=target,echo_reduce=reduce,check_duplicates=review)
        plan.validate()
        return plan

    def open_last(self):
        from unified_gui import show_error
        try:open_folder(Path(self.app.parallel_last_output))
        except OSError as exc:show_error(self.win,str(exc))

    def start(self):
        from unified_gui import show_error
        try:
            plan=self.collect_plan()
            if start_parallel(self.app,plan):
                self.win.destroy()
        except (OSError,ValueError,KeyError) as exc:
            show_error(self.win,str(exc))
