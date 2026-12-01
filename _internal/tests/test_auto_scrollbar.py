"""Real Tk checks for scrollbars that disappear when all content fits."""
import os
import sys
from pathlib import Path
import tkinter as tk
from tkinter import ttk
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ui_controls import AutoScrollbar
from test_v25_studio_ui import StudioGUIFixture

class AutoScrollTests(StudioGUIFixture):
    def test_log_scrollbar_shows_on_overflow_then_hides_on_clear(self):
        box=self.app.logbox
        bar=next(w for w in box.master.winfo_children() if isinstance(w,AutoScrollbar))
        box.configure(state='normal')
        box.delete('1.0','end')
        self.root.update()
        self.assertFalse(bar.winfo_ismapped())
        box.insert('end','sample log\n'*100)
        self.root.update()
        self.assertTrue(bar.winfo_ismapped())
        box.delete('1.0','end')
        box.configure(state='disabled')
        self.root.update()
        self.assertFalse(bar.winfo_ismapped())

    def test_queue_vertical_bar_follows_actual_rows(self):
        tree=self.app.tree
        bar=next(w for w in tree.master.winfo_children()
                 if isinstance(w,AutoScrollbar) and str(w.cget('orient'))=='vertical')
        self.root.update()
        self.assertFalse(bar.winfo_ismapped())
        for i in range(80):
            tree.insert('', 'end', values=(str(i),))
        self.root.update()
        self.assertTrue(bar.winfo_ismapped())
        tree.delete(*tree.get_children())
        self.root.update()
        self.assertFalse(bar.winfo_ismapped())

    def test_packed_canvas_restores_bar_when_content_grows(self):
        win=tk.Toplevel(self.root)
        try:
            frame=ttk.Frame(win)
            frame.pack(fill='both',expand=True)
            canvas=tk.Canvas(frame,width=200,height=100,highlightthickness=0)
            bar=AutoScrollbar(frame,orient='vertical',command=canvas.yview)
            canvas.configure(yscrollcommand=bar.set)
            bar.pack(side='right',fill='y')
            canvas.pack(side='left',fill='both',expand=True)
            win.geometry('320x240')
            canvas.configure(scrollregion=(0,0,100,10))
            self.root.update()
            self.assertFalse(bar.winfo_ismapped())
            canvas.configure(scrollregion=(0,0,100,1000))
            self.root.update()
            self.assertTrue(bar.winfo_ismapped())
            self.assertEqual(frame.pack_slaves()[0],bar)
            canvas.configure(scrollregion=(0,0,100,10))
            self.root.update()
            self.assertFalse(bar.winfo_ismapped())
        finally:
            win.destroy()

if __name__=='__main__':
    unittest.main()
