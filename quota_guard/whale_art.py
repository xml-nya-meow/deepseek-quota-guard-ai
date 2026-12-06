"""Ship the artwork with Tk so rendering the dashboard never needs a network or a model."""
from pathlib import Path
import tkinter as tk


ASSETS = Path(__file__).resolve().parent / 'assets'
DEEP_SEA = '#031238'


def window_icon(root):
    try:
        mark = tk.PhotoImage(master=root, file=str(ASSETS / 'whale-icon.png'))
    except tk.TclError:
        return None
    root.iconphoto(True, mark)
    pixels = max(24, root.winfo_pixels('24p'))
    return mark.subsample(max(1, round(mark.width() / pixels)))


class WhaleArtwork(tk.Canvas):
    """A separately clipped illustration leaves every button and label in the text column."""
    def __init__(self, parent):
        super().__init__(parent, background=DEEP_SEA, width=1, height=1,
                         borderwidth=0, highlightthickness=0, takefocus=False)
        try:
            self.original = tk.PhotoImage(master=self, file=str(ASSETS / 'whale-banner.png'))
        except tk.TclError:
            self.original = None
            return
        self.scaled = None
        self.factor = 0
        self.item = self.create_image(0, 0, anchor='e')
        self.bind('<Configure>', self._size)

    def _size(self, event):
        # The composition is right-aligned. Keep the character in view when the
        # user narrows the window, and resample only when the scale changes.
        factor = max(1, round(.90 * self.original.height() / max(1, event.height)))
        if factor != self.factor:
            self.factor = factor
            self.scaled = self.original if factor == 1 else self.original.subsample(factor)
            self.itemconfigure(self.item, image=self.scaled)
        inset = max(0, round(.43 * self.scaled.width() - event.width))
        self.coords(self.item, event.width + inset, event.height // 2)
