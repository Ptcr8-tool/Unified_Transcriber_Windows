"""Real Tk dialog: explicit media selection, role defaults, editable labels."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from test_v25_studio_ui import StudioGUIFixture
from parallel_audio_ui import ParallelAudioDialog
from channel_audio import parse_audio_channels

class ChannelGuiTests(StudioGUIFixture):
    def test_stereo_preset_and_four_independent_audio_streams(self):
        self.app.config.self_speaker_name='本人サンプル'
        source=self.folder/'sample.m4a'
        source.write_bytes(b'dummy')
        dialog=ParallelAudioDialog(self.app)
        try:
            stereo=parse_audio_channels({'streams':[dict(index=0,channels=2,sample_rate='48000')]})
            self.assertTrue(dialog.load_media(source,stereo))
            self.root.update()
            plan=dialog.collect_plan()
            self.assertEqual([(t.speaker,t.diarize) for t in plan.tracks],[('PC',True),('本人サンプル',False)])
            self.assertEqual(plan.source_file,source)
            self.assertFalse(plan.mix)
            self.assertFalse(plan.echo_reduce)
            self.assertTrue(plan.check_duplicates)
            self.assertEqual((plan.echo_reference,plan.echo_target),((0,0),(0,1)))
            dialog.echo_reduce.set(True)
            dialog.sync_options()
            self.assertTrue(dialog.collect_plan().echo_reduce)
            dialog.channel_modes[0].set('除外')
            dialog.sync_options()
            self.assertEqual(len(dialog.collect_plan().tracks),1)
            self.assertFalse(dialog.collect_plan().echo_reduce)
            self.assertFalse(dialog.collect_plan().check_duplicates)
            movie=self.folder/'four.mov'
            movie.write_bytes(b'dummy')
            channels=parse_audio_channels({'streams':[dict(index=i,channels=1,sample_rate='48000') for i in range(1,5)]})
            self.assertTrue(dialog.load_media(movie,channels))
            self.root.update()
            self.assertEqual(len(dialog.collect_plan().tracks),4)
            dialog.channel_modes[0].set('名前固定')
            dialog.entries[0][1].set('参加者A')
            self.assertEqual(dialog.collect_plan().tracks[0].speaker,'参加者A')
            self.assertFalse(dialog.collect_plan().tracks[0].diarize)
            dialog.sync_options()
            self.assertEqual(dialog.echo_target.get(),dialog.channel_labels[(1,0)])
            dialog.echo_reduce.set(True)
            self.assertTrue(dialog.collect_plan().echo_reduce)
            self.assertNotEqual(dialog.collect_plan().echo_reference,dialog.collect_plan().echo_target)
        finally:
            dialog.win.destroy()

if __name__=='__main__':
    unittest.main()
