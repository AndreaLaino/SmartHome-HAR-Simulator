"""Fixed-height status text that cannot move neighbouring controls."""

import tkinter as tk
from tkinter.scrolledtext import ScrolledText


def fixed_status_box(parent, variable, *, height=3):
    """Show ``variable`` in a read-only, scrollable box of constant height.

    A wrapped label grows with long messages, such as errors, and moves nearby
    buttons after layout. The full text stays available by scrolling or copying.
    """
    box = ScrolledText(parent, height=height, width=1, wrap="word", font="TkDefaultFont",
                       relief="flat", borderwidth=0, takefocus=0)
    top = box.winfo_toplevel()
    pending = [True]

    def show(*_args):
        if not box.winfo_exists():
            return
        if not box.winfo_viewable():
            # Rewriting a Text in a withdrawn window while a loading modal owns
            # focus can stall Tk's macOS event loop. Refresh when it is shown.
            pending[0] = True
            return
        pending[0] = False
        box.configure(state="normal")
        box.delete("1.0", tk.END)
        box.insert("1.0", variable.get())
        box.configure(state="disabled")
        box.yview_moveto(0)

    def forget(event):
        if event.widget is box:
            try:
                variable.trace_remove("write", trace)
            except (tk.TclError, ValueError):
                pass

    def mapped(event):
        if event.widget is top and pending[0]:
            show()

    show()
    trace = variable.trace_add("write", show)
    box.bind("<Destroy>", forget, add="+")
    box.bind("<Map>", lambda _event: show() if pending[0] else None, add="+")
    top.bind("<Map>", mapped, add="+")
    return box
