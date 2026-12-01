"""Folder import for synchronized participant tracks, independent of concatenation."""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog

from core import BY_ID, default_directory
from media_tools import AUDIO_FORMATS, BITRATES
from parallel_audio import ParallelPlan, Track, scan_tracks, speaker_from_filename, parse_offset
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
        self.entries=[]
        body,footer=scrollable_body(self.win,padding=(18,14))
        ttk.Label(body,text=self.tr('話者別に同期された音声ファイルを1つのタイムラインへ',
                  'Combine synchronized participant tracks on a common timeline'),
                  style='Section.TLabel',wraplength=850).pack(anchor='w')
        ttk.Label(body,text=self.tr(
            'Craigのparallel出力など、開始時点が同期した音声が対象です。連結ではなく同時再生でMixを作り、個別に認識した発話を時刻順で統合します。音声のない時間や途中参加・退出を詰めません。',
            'For time-aligned recordings such as Craig parallel exports. Mix tracks simultaneously and merge independently recognized utterances by timestamp. Silence and late joins are not removed.'),
            wraplength=850).pack(anchor='w',pady=(3,10))
        self.path_row(body,self.tr('音声フォルダー（直下のみ）','Audio folder (direct children only)'),
                      self.source,self.browse_source,readonly=True)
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
        self.render_tracks(())
        self.path_row(body,self.tr('出力先（新しい結果フォルダーを作成）','Output root (a new result folder is created)'),
                      self.output,self.browse_output)
        settings=ttk.LabelFrame(body,text=self.tr('処理と出力','Processing & output'),padding=(10,8))
        settings.pack(fill='x',pady=(12,6))
        ttk.Checkbutton(settings,text=self.tr('話者別に文字起こしし、時系列Merge','Transcribe each speaker and merge chronologically'),
                        variable=self.make_text,command=self.sync_options).grid(row=0,column=0,columnspan=4,sticky='w',pady=3)
        ttk.Label(settings,text=self.tr('選択中の認識モデル（話者分離なし）','Selected ASR model (without diarization)')).grid(row=1,column=0,sticky='w',pady=3)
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
            '結果: merged_<元フォルダー名>.txt / .csv、mix_<元フォルダー名>、tracks_<元フォルダー名> フォルダー・JSON。未完了時は merged_partial_<元フォルダー名> を出力します。通常の発話は細切れを抑える目安（80文字・10秒）でまとめ、字幕向け分割を有効にしている場合はその設定を優先します。元音声・途中結果を保持します。既存のMixは取り込み前に除いてください。',
            'Outputs: merged_<source folder>.txt / .csv, mix_<source folder>, and tracks_<source folder> directory / JSON. Incomplete results use merged_partial_<source folder>. Default utterance grouping targets 80 characters / 10 seconds; explicit caption settings take priority. Originals and recovery files are retained. Remove any existing mix before importing.'),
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
        chosen=filedialog.askdirectory(parent=self.win,initialdir=self.source.get() or str(Path.home()))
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
        self.source.set(str(folder))
        if self.app.config.output_same_as_input:
            self.output.set(str(folder))
        self.render_tracks(tracks)
        return True

    def render_tracks(self,tracks):
        for widget in self.track_table.winfo_children():
            if int(widget.grid_info()['row'])>0:
                widget.destroy()
        self.entries=[]
        for index,t in enumerate(tracks,1):
            speaker=tk.StringVar(self.win,t.speaker)
            offset=tk.StringVar(self.win,f'{t.offset_ms/1000:g}')
            ttk.Label(self.track_table,text=t.path.name,wraplength=330).grid(row=index,column=0,sticky='w',padx=4,pady=3)
            ttk.Entry(self.track_table,textvariable=speaker,width=35).grid(row=index,column=1,sticky='ew',padx=4,pady=3)
            ttk.Entry(self.track_table,textvariable=offset,width=12).grid(row=index,column=2,sticky='w',padx=4,pady=3)
            self.entries.append((t.path,speaker,offset))
        if tracks:
            self.count.set(f'{len(tracks)} '+self.tr('トラック','tracks'))
        if hasattr(self,'go'):
            self.sync_options()

    def reset_names(self):
        # Explicit reset rather than destroying manually edited labels whenever
        # a checkbox is changed. Offsets are kept.
        if not self.entries:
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

    def sync_options(self):
        self.text_combo.configure(state='readonly' if self.make_text.get() else 'disabled')
        for combo in self.mix_controls:
            combo.configure(state='readonly' if self.make_mix.get() else 'disabled')
        self.go.configure(state='normal' if self.entries and (self.make_text.get() or self.make_mix.get()) else 'disabled')

    def collect_plan(self):
        if self.folder is None or not self.output.get().strip():
            raise ValueError('音声フォルダーと出力先を指定してください。')
        plan=ParallelPlan(self.folder,Path(self.output.get().strip()).expanduser(),
            tuple(Track(path,speaker.get().strip(),parse_offset(offset.get())) for path,speaker,offset in self.entries),
            transcript=self.make_text.get(),mix=self.make_mix.get(),
            transcript_mode={'TXT':'txt','CSV':'csv','TXT + CSV':'both'}[self.text_format.get()],
            mix_format=self.mix_format.get(),bitrate=self.bitrate.get(),
            channels=int(self.channels.get()),sample_rate=int(self.sample_rate.get()),
            blank_lines=self.app.config.txt_blank_lines)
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
