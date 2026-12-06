"""Python automation: find the three largest files, spotlight them, and zip them.

    tfx run examples/api_demo.py --cd ~/Downloads

`fx` is injected by tfx. Every command is a method (keyword arguments become --flags),
so you can mix the explorer's commands with ordinary Python.
"""
import os

fx.sort("size", reverse=True)
big = [n for n in fx.entries if os.path.isfile(os.path.join(fx.cwd, n))][:3]
if not big:
    fx.say("no files here")
    fx.exit()

fx.say("largest: " + ", ".join(big))
for name in big:
    fx.focus(name)
    fx.highlight(name, kind="focus", ttl=1.5)   # spotlight it for a moment
    fx.mark()                                   # ...and add it to the selection

total = fx.size(bytes=True)                     # size of the selection
fx.compress("biggest.zip")
fx.select_none()
fx.say(f"zipped {len(big)} files ({total:,} bytes)")
