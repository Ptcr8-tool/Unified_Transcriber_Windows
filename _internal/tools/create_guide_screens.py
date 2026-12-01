"""Create documentation screenshots from real widgets and synthetic data.

Run in a desktop or virtual display with Tk and Pillow installed. It does not record,
transcribe, write registry entries or save user settings. A pinned, SHA-256-verified
TkDND wheel may be downloaded to capture the real drag-and-drop state.
"""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import argparse
import hashlib
import json
import os
import subprocess
import time
import sys
import tempfile
import tkinter as tk

from PIL import ImageGrab

CODE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE_DIR))
from dnd_support import ensure_drag_drop

# Refuse to publish a capture showing a broken drag-and-drop status.
if not ensure_drag_drop():
    raise RuntimeError('Pinned TkDND wheel is required for screenshot capture')

import unified_gui as gui
from core import Config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=CODE_DIR / 'docs' / 'images')
    args = parser.parse_args()
    images = args.output.resolve()
    images.mkdir(parents=True, exist_ok=True)
    captured = []
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='sample-guide-')))
        config = Config(profile='faster-res', output_dir='C:/Sample/Transcriptions',
            output_root='C:/Sample/Documents/UnifiedTranscriber', theme_mode='light',
            onboarding_seen=True, capture_setup_complete=True, ui_language='ja',
            update_check_mode='never',
            live_recording_dir='C:/Sample/Recordings', gamebar_captures_dir='C:/Sample/Captures')
        stack.enter_context(patch.dict(os.environ, {'HF_TOKEN': ''}))
        stack.enter_context(patch.object(gui, 'load_config', return_value=config))
        for target in ('unified_gui.save_config', 'core.save_config',
                       'studio_workflow.save_config', 'hotkey_ui.save_config',
                       'unified_gui.ensure_output_directories'):
            stack.enter_context(patch(target))
        stack.enter_context(patch.object(gui, 'CODE_DIR', folder))
        stack.enter_context(patch.object(gui, 'resolve_hf_token', side_effect=lambda cfg, save: ('', cfg, '')))
        stack.enter_context(patch.object(gui.UnifiedApp, 'media_tools_ready', return_value=True))
        diagnostic = SimpleNamespace(session_path=Path('C:/Sample/Logs/session.log'),
            error_path=Path('C:/Sample/Logs/errors.log'), folder=folder,
            write=MagicMock(), error=MagicMock(), token='')
        stack.enter_context(patch.object(gui, 'SessionLogs', return_value=diagnostic))
        stack.enter_context(patch('screen_capture.windows', return_value=[('サンプル会議', 100)]))
        root = gui.TkinterDnD.Tk() if gui.TkinterDnD is not None else tk.Tk()
        errors = []
        root.report_callback_exception = lambda *exc: errors.append(str(exc[1]))
        app = gui.UnifiedApp(root)
        root.geometry('1180x900+20+20')
        root.update()

        def capture(name, win, *, lift=True):
            if lift:
                win.lift()
            root.update_idletasks()
            root.update()
            x, y = win.winfo_rootx(), win.winfo_rooty()
            width, height = win.winfo_width(), win.winfo_height()
            if not win.winfo_ismapped() or x < 0 or y < 0 or x+width > root.winfo_screenwidth() or y+height > root.winfo_screenheight():
                raise RuntimeError(f'Unmapped or off-screen capture: {name}: {x},{y} {width}x{height}')
            picture = ImageGrab.grab(bbox=(x, y, x+width, y+height),
                xdisplay=os.environ.get('DISPLAY')).convert('RGB')
            if picture.size != (width,height) or len(picture.getcolors(256) or ()) == 1:
                raise RuntimeError(f'Invalid capture: {name}')
            destination = images / name
            picture.save(destination, optimize=True)
            captured.append({'file':name,'width':width,'height':height,
                             'sha256':hashlib.sha256(destination.read_bytes()).hexdigest()})
            print(name, width, height, flush=True)

        def finish(win):
            for job in root.tk.call('after', 'info'):
                try:
                    root.tk.call('after', 'cancel', job)
                except tk.TclError:
                    pass
            if win.winfo_exists():
                win.destroy()
            root.update()

        samples = []
        for name in ('sample_meeting_01.wav', 'sample_interview_02.mp4', 'sample_recording_03.wav'):
            sample = folder/name
            sample.write_bytes(b'RIFF sample')
            samples.append(sample)
        app._add_paths(samples)
        rows = app.tree.get_children()
        if len(rows) != len(samples):
            raise RuntimeError('サンプルが想定どおり追加されていません。')
        app.tree.set(rows[0], 'state', '完了')
        app.tree.selection_set(rows[0])
        for key in app.tree.get_children():
            app.tree.set(key, 'destination', 'C:/Sample/Transcriptions')
        app.status.set('サンプル会議の文字起こしが完了しました。')
        for widget, value in ((app.recognized_box,
            '[00:00:01] SPEAKER_00: サンプル会議を開始します。\n\n'
            '[00:00:05] SPEAKER_01: 本日の確認事項を共有します。\n\n'
            '[00:00:10] SPEAKER_00: 次の項目に進みます。\n'),
            (app.logbox, 'sample_meeting_01.wav\n文字起こしが完了しました。\n'
             '保存先: C:/Sample/Transcriptions\n')):
            widget.configure(state='normal')
            widget.delete('1.0', 'end')
            widget.insert('end', value)
            widget.configure(state='disabled')
        capture('main-light.png', root)
        from ui_locale import set_language, translate_widgets
        app.config.ui_language = 'en'
        set_language('en'); translate_widgets(root)
        capture('main-english.png', root)
        app.config.ui_language = 'ja'
        set_language('ja'); translate_widgets(root)

        # Capture the current top menus from real widgets, not from a drawing
        # or from the legacy nested navigation screenshot.  The floating
        # Toplevel must remain above the root for full-window captures.
        def capture_menu(label, filename, *, category=None, panel_only=False):
            button = next(item for item in app.ui.drawer_buttons
                          if item.cget('text') == label)
            button.toggle()
            root.update_idletasks()
            root.update()
            if category is not None:
                button.show_group(category)
                root.update()
            if panel_only:
                capture(filename, button.panel)
            else:
                button.panel.lift()
                capture(filename, root, lift=False)
            button.close()
            root.update()

        capture_menu('設定・診断', 'menu-light.png', category='操作・設定')
        capture_menu('ツール', 'menu-tools.png', panel_only=True)
        capture_menu('ツール', 'menu-tools-full.png')
        capture_menu('録音・録画', 'menu-recording.png', panel_only=True)
        capture_menu('設定・診断', 'menu-support.png', category='サポート')
        app.ui.theme_var.set('dark')
        app.ui._apply_appearance(True)
        capture('main-dark.png', root)
        capture_menu('設定・診断', 'menu-dark.png', category='操作・設定')
        app.ui.theme_var.set('light')
        app.ui._apply_appearance(False)
        root.geometry('900x640+20+20')
        capture('main-compact.png', root)
        capture_menu('設定・診断', 'menu-compact.png', category='操作・設定')
        root.geometry('1180x900+20+20')
        root.update()
        dialog = gui.SettingsDialog(app)
        dialog.output_tab.master.select(dialog.output_tab)
        dialog.win.geometry('850x780+20+20')
        capture('settings.png', dialog.win)
        dialog.asr_tab.master.select(dialog.asr_tab)
        capture('settings-model.png', dialog.win)
        dialog.speaker_tab.master.select(dialog.speaker_tab)
        capture('settings-diarization.png', dialog.win)
        finish(dialog.win)
        from settings_ui import SettingsExportDialog
        dialog = SettingsExportDialog(app)
        dialog.path.set('C:/Sample/transcriber-settings.json')
        capture('settings-export.png', dialog.win)
        finish(dialog.win)

        dialog = gui.LiveCaptureDialog(app)
        dialog.win.geometry('820x1300+20+20')
        dialog.source.set('マイク＋PC再生音（同時録音）')
        dialog.recording_channels.set('L：PC音 / R：マイク')
        capture('guide-recording.png', dialog.win)
        dialog.mode.set('録音のみ')
        dialog.post_transcribe.set(True)
        capture('guide-record-only.png', dialog.win)
        finish(dialog.win)

        dialog = gui.GameBarRecordingDialog(app)
        dialog.win.geometry('820x1340+20+20')
        dialog.realtime.set(True)
        dialog._refresh_live_controls()
        capture('guide-gamebar.png', dialog.win)
        finish(dialog.win)
        dialog = gui.StandardRecordingDialog(app)
        dialog.video.set('C:/Sample/Captures/sample_meeting.mp4')
        dialog.audio.set('C:/Sample/Recordings/sample_meeting.wav')
        dialog.dest.set('C:/Sample/Recordings')
        dialog.offset.set('0.125')
        dialog.win.geometry('860x1000+20+20')
        capture('guide-video-import.png', dialog.win)
        finish(dialog.win)

        sample = folder / 'sample_meeting.txt'
        sample.write_text('[00:00:01] SPEAKER_00: サンプル会議を開始します。\n'
            '[00:00:05] SPEAKER_01: 本日の確認事項を共有します。\n'
            '[00:00:10] SPEAKER_00: 次の項目に進みます。\n', encoding='utf-8')
        dialog = gui.SpeakerEditDialog(app, sample)
        dialog.input.set('C:/Sample/Transcriptions/sample_meeting.txt')
        root.update_idletasks()
        dialog.output.set('C:/Sample/Transcriptions/sample_meeting_names.txt')
        for speaker, variable in dialog.rename_vars.items():
            variable.set('話者A' if speaker == 'SPEAKER_00' else '話者B')
        dialog._expand_all()
        dialog.win.geometry('860x780+20+20')
        capture('guide-speakers.png', dialog.win)
        finish(dialog.win)

        dialog = gui.ConcatDialog(app, 'text')
        dialog.win.geometry('1120x900+20+20')
        dialog.listbox.column('filename', width=240, minwidth=180)
        dialog.destination_mode.set('custom')
        dialog.custom_folder.set('C:/Sample/Merged')
        for index in (1, 2):
            dialog.listbox.insert('', 'end', values=(index, f'sample_part_{index:02}.txt',
                '2000-01-01 09:00', '2000-01-01 09:00', '2000-01-01 09:00', 'サンプルの録音日時'))
        dialog.folder_display.set('C:/Sample/Merged')
        dialog.filename.set('sample_joined.txt')
        dialog.folder_display.set('C:/Sample/Merged')
        dialog.output.set('C:/Sample/Merged/sample_joined.txt')
        dialog.move_originals.set(True)
        capture('guide-merge.png', dialog.win)
        finish(dialog.win)

        dialog = gui.BulkSetupDialog(app)
        dialog._load_preset('recommended-cpu')
        dialog.win.geometry('860x760+20+20')
        capture('guide-setup.png', dialog.win)
        finish(dialog.win)

        # New features: use the real dialog and scan a synthetic folder.  No
        # recording, inference, mixing or personal files enter the captures.
        from parallel_audio_ui import ParallelAudioDialog
        source = folder / 'craig-sample-meeting-para'
        source.mkdir()
        for n, speaker in enumerate(('sample_A','sample_B','sample_C','sample_D','sample_E'),1):
            (source / f'{n}-{speaker}.aac').write_bytes(b'documentation placeholder')
        def parallel_dialog():
            dialog = ParallelAudioDialog(app)
            assert dialog.load_folder(source)
            dialog.source.set('C:/Sample/Recordings/craig-sample-meeting-para')
            dialog.output.set('C:/Sample/Transcriptions')
            for (path, label, offset), speaker in zip(dialog.entries, ('司会','参加者A','参加者B','参加者C','参加者D')):
                label.set(speaker)
            dialog.win.geometry('980x1160+20+20')
            return dialog
        dialog = parallel_dialog()
        capture('guide-parallel.png', dialog.win)
        dialog.make_text.set(False)
        dialog.sync_options()
        capture('guide-parallel-mix-only.png', dialog.win)
        finish(dialog.win)
        app.ui.theme_var.set('dark')
        app.ui._apply_appearance(True)
        dialog = parallel_dialog()
        capture('guide-parallel-dark.png', dialog.win)
        finish(dialog.win)
        app.ui.theme_var.set('light')
        app.ui._apply_appearance(False)

        from hints_dialog import HintsDialog
        app.config.hint_enabled = True
        app.config.hint_groups = {'共通':[{'term':'サンプル会議','reading':'さんぷるかいぎ'},
            {'term':'青葉スタジオ','reading':'あおばすたじお'}],
            '取材':[{'term':'会議資料','reading':'かいぎしりょう'}]}
        app.config.hint_selected_groups = ['取材']
        dialog = HintsDialog(app)
        capture('guide-hints.png',dialog.win)
        finish(dialog.win)

        win = app.edit_ui_language()
        capture('guide-language.png', win)
        finish(win)
        dialog = app.edit_shortcuts()
        for key,value in (('live','ctrl+alt+r'),('gamebar','ctrl+alt+g'),('stop','ctrl+alt+s')):
            dialog.variables[key].set(value)
        capture('guide-shortcuts.png',dialog.win)
        finish(dialog.win)
        dialog = app.edit_background()
        capture('guide-background.png',dialog.win)
        finish(dialog.win)
        app.edit_runtime_limits()
        win = root.grab_current()
        capture('guide-runtime-limits.png',win)
        finish(win)

        # Reproduce two stop-button states using existing GUI events and a fake
        # recording state only. Do not call stop_all or start any recording.
        app._begin_work()
        app.live_active=True
        app._set_busy(True,'サンプル録音中（操作説明用）')
        from engine_progress import EngineUpdate
        app._show_progress(EngineUpdate('録音中',fraction=None,detail='サンプル表示'))
        capture('main-recording-stop.png',root)
        app.live_active=False
        app._arm_top_stop()
        app.top_stop_ready_at=time.monotonic()-1
        app.ui.refresh_top_stop()
        app.status.set('録音保存後の文字起こし中（操作説明用）')
        app._show_progress(EngineUpdate('音声認識',fraction=0.42,detail='サンプル表示'))
        capture('main-all-stop.png',root)
        app._set_busy(False,'サンプル会議の文字起こしが完了しました。')

        # New setup/update windows use the same real controls. Only the installed
        # version lookup is synthetic; no install or update action is invoked.
        import installer_ui
        # Avoid host-dependent home paths in installer screenshots.
        stack.enter_context(patch.object(installer_ui, 'default_output_root',
            return_value=Path('C:/Sample/Documents/UnifiedTranscriber')))
        # Exercise the actual first-run language prompt without installing.
        def capture_installer_language():
            children=[w for w in root.winfo_children()
                      if isinstance(w,tk.Toplevel) and w.winfo_exists() and w.title()=='Language / 言語']
            if len(children)!=1:
                errors.append('Installer language window not found')
                for child in children:child.destroy()
                return
            win=children[0]
            try:
                win.geometry('540x300+20+20')
                capture('guide-install-language.png',win)
            finally:
                win.destroy()
        root.after(100,capture_installer_language)
        installer_ui.select_installer_language(root,'ja')
        root.deiconify()
        root.update()
        from installation import InstallationInfo
        args = SimpleNamespace(target=Path('C:/Sample/UnifiedTranscriber'),
            uninstall=False, update=False, wait_pid=None)
        fresh = InstallationInfo(args.target, 'new', None, ('install',))
        with patch('installer_ui.inspect_installation', return_value=fresh):
            window = tk.Toplevel(root)
            wizard = installer_ui.InstallerWindow(window, args)
            wizard.output_location.set('C:/Sample/Documents/UnifiedTranscriber')
            wizard.minimal.set(True)
            window.geometry('880x810+20+20')
            capture('guide-install.png', window)
            wizard.close()
        installed = InstallationInfo(args.target, 'current', installer_ui.APP_VERSION,
            ('repair', 'uninstall', 'cancel'), registered_program=True, create_shortcut=True)
        with patch('installer_ui.inspect_installation', return_value=installed):
            window = tk.Toplevel(root)
            wizard = installer_ui.InstallerWindow(window, args)
            wizard.output_location.set('C:/Sample/Documents/UnifiedTranscriber')
            window.geometry('880x810+20+20')
            capture('guide-maintenance.png', window)
            wizard.close()
        from update_ui import UpdateController, UpdateSettingsDialog
        controller = UpdateController(app)
        dialog = UpdateSettingsDialog(controller)
        dialog.win.geometry('720x550+20+20')
        capture('guide-updates.png', dialog.win)
        dialog.close()
        from update_ui import UpdateAvailableDialog, UpdateProgressDialog
        info=SimpleNamespace(version='1.0.7',setup_size=75600000,has_provenance=True)
        dialog=UpdateAvailableDialog(controller,info)
        capture('guide-update-available.png',dialog.win)
        finish(dialog.win)
        dialog=UpdateProgressDialog(controller)
        dialog.update_transfer('installer',32*1048576,75600000)
        capture('guide-update-progress.png',dialog.win)
        dialog.bar.stop()
        finish(dialog.win)
        controller.close()
        app.busy = False
        app.close()
        if errors:
            raise RuntimeError('Tk callback errors: '+repr(errors))
    manifest={'app_version':gui.APP_VERSION,
              'source_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=CODE_DIR.parent,text=True).strip(),
              'display':'Tk / Linux virtual display; synthetic examples, no actual recording or recognition',
              'images':sorted(captured,key=lambda row:row['file'])}
    (images/'screenshots.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


if __name__ == '__main__':
    main()
