"""Exercise the real Tk import form."""
from pathlib import Path
import sys
from unittest.mock import patch
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import test_v25_studio_ui as fixtures
from parallel_audio_ui import ParallelAudioDialog

class ParallelGuiTests(fixtures.StudioGUIFixture):
    def test_folder_import_edit_names_offsets_and_independent_mix_selection(self):
        folder=self.folder/'craig-para';folder.mkdir()
        for name in ('1-pa_tt_ii.aac','2-peco_25.aac','3-silent.aac'):
            (folder/name).write_bytes(b'source')
        dialog=self.app.ui._dialog('parallel_audio')
        try:
            self.root.update()
            self.assertTrue(dialog.go.instate(['disabled']))
            self.assertTrue(dialog.load_folder(folder))
            self.assertFalse(dialog.go.instate(['disabled']))
            self.assertEqual([item[1].get() for item in dialog.entries],['pa_tt_ii','peco_25','silent'])
            dialog.entries[0][1].set('Speaker A')
            dialog.entries[1][2].set('0.125')
            dialog.output.set(str(self.folder/'results'))
            dialog.make_text.set(False);dialog.make_mix.set(True)
            dialog.mix_format.set('wav');dialog.sync_options()
            plan=dialog.collect_plan()
            self.assertFalse(plan.transcript)
            self.assertTrue(plan.mix)
            self.assertEqual(plan.mix_format,'wav')
            self.assertEqual(plan.tracks[0].speaker,'Speaker A')
            self.assertEqual(plan.tracks[1].offset_ms,125)
            with patch('parallel_audio_ui.start_parallel',return_value=True) as start:
                dialog.start()
                self.assertEqual(start.call_args.args[1],plan)
            self.assertFalse(dialog.win.winfo_exists())
        finally:
            if dialog.win.winfo_exists():dialog.win.destroy()

    def test_english_dialog_builds_and_busy_action_is_disabled(self):
        self.app.config.ui_language='en'
        dialog=ParallelAudioDialog(self.app)
        try:
            self.root.update()
            self.assertIn('Parallel audio',dialog.win.title())
            self.assertTrue(dialog.make_text.get())
            self.assertTrue(dialog.make_mix.get())
        finally:
            dialog.win.destroy()
        self.app._set_busy(True)
        self.assertEqual(str(self.app.ui.actions['parallel_audio'].cget('state')),'disabled')
        self.app._set_busy(False)

if __name__=='__main__':
    unittest.main()
