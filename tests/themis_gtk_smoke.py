"""Execute the real GTK callbacks against the disposable mock, never a live socket."""
from pathlib import Path
import runpy
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
preview = runpy.run_path(str(ROOT/'tools/rio-runtime/nas/themis-preview.py'))
from core.execution.themis_gtk import Inbox, GLib, Gdk, Gtk


def until(check, seconds=5):
    end = time.monotonic()+seconds
    context = GLib.MainContext.default()
    while not check():
        if time.monotonic()>end:
            raise AssertionError('GTK condition timeout')
        context.iteration(False)
        time.sleep(.005)


def ready():
    until(lambda: w.prompt and w.prompt.approve.get_sensitive() and not w.busy)
    assert w.prompt.approve.get_allocated_width()>0
    assert w.prompt.approve.get_allocated_height()>0


def screenshot(widget, name):
    if len(sys.argv)==2 and Gdk.Display.get_default().get_name().startswith(':'):
        start=time.monotonic()
        until(lambda: time.monotonic()-start>.15)
        target=widget.get_window()
        pix=Gdk.pixbuf_get_from_window(target,0,0,target.get_width(),target.get_height())
        pix.savev(str(Path(sys.argv[1])/(name+'.png')),'png',[],[])


with preview['fixture']() as (desktop, adapter):
    w=Inbox(desktop,preview=True)
    w.show_all()
    w.refresh()
    ready()
    assert w.get_title()=='디케(Dike)  ·  미리보기'
    assert w.prompt.get_title()=='디케(Dike)  ·  모의 요청'
    assert w.prompt.remember.get_visible() and not w.prompt.remember.get_active()
    assert not adapter.sent and not desktop.poll()['rules']
    screenshot(w.prompt,'prompt')
    first=w.prompt.item
    w.prompt.close()
    until(lambda: not w.prompt)
    assert len(desktop.poll()['pending'])==3 and not adapter.sent
    start=time.monotonic()
    until(lambda: time.monotonic()-start>.18)
    screenshot(w,'inbox')
    w.pages['pending'].get_children()[0].get_children()[-1].clicked()
    ready()
    assert w.prompt.item==first
    w.prompt.remember.set_active(True)
    w.prompt.reject.clicked()
    ready()
    assert desktop.poll()['rules'][0]['decision']=='deny'
    assert not w.prompt.remember.get_visible() and not adapter.sent
    w.prompt.approve.clicked()
    ready()
    assert adapter.sent==['demo_other']
    assert w.prompt.item['risk']=='reconfirm' and not w.prompt.remember.get_visible()
    w.prompt.approve.clicked()
    until(lambda: w.prompt and w.prompt.second)
    assert not w.prompt.approve.get_sensitive()
    assert adapter.sent==['demo_other']
    ready()
    # A lost poll must not restore the second click as a one-click approval.
    old_second=w.prompt
    poll=desktop.poll
    desktop.poll=lambda: (_ for _ in ()).throw(ConnectionError())
    w.refresh()
    until(lambda: not w.busy and not w.online and not w.prompt)
    desktop.poll=poll
    w.refresh()
    ready()
    assert w.prompt.item==old_second.item and w.prompt.second is None
    old_second.choose(True)
    assert not w.sending and adapter.sent==['demo_other']
    w.prompt.approve.clicked()
    until(lambda: w.prompt and w.prompt.second)
    assert not w.prompt.approve.get_sensitive() and adapter.sent==['demo_other']
    ready()
    w.prompt.approve.clicked()
    until(lambda: not w.busy and not w.prompt and not w.previous['pending'])
    assert adapter.sent==['demo_other','demo_delete']
    w.stack.set_visible_child_name('rules')
    w.pages['rules'].get_children()[0].get_children()[-1].clicked()
    dialog,=[p for p in Gtk.Window.list_toplevels() if isinstance(p,Gtk.MessageDialog)]
    dialog.response(Gtk.ResponseType.OK)
    until(lambda: not w.busy and not w.previous['rules'])
    assert not desktop.poll()['rules']
    w.destroy()

with preview['fixture']() as (desktop, adapter):
    w=Inbox(desktop,preview=True)
    w.show_all()
    w.refresh()
    ready()
    w.prompt.remember.set_active(True)
    w.prompt.approve.clicked()
    ready()
    assert adapter.sent==['demo_direct']
    assert desktop.poll()['rules'][0]['decision']=='allow'
    assert not w.prompt.remember.get_active()
    w.now=lambda: w.prompt.item['expires']
    w.prompt.tick()
    assert not w.prompt.approve.get_sensitive() and not w.prompt.reject.get_sensitive()
    w.now=time.time
    desktop.poll=lambda: (_ for _ in ()).throw(ConnectionError())
    w.refresh()
    until(lambda: not w.busy and not w.online and not w.prompt)
    assert not w.stack.get_sensitive() and adapter.sent==['demo_direct']
    w.destroy()

# Closing the inbox during a slow read must discard even a valid late reply.
with preview['fixture']() as (desktop, adapter):
    w=Inbox(desktop,preview=True)
    snapshot=desktop.poll()
    started,release=threading.Event(),threading.Event()
    finished=[]
    finish=w.finish
    def slow_read():
        started.set()
        if not release.wait(5):
            raise TimeoutError()
        return snapshot
    def track_finish(*args):
        finish(*args)
        finished.append(args[-1])
    desktop.poll=slow_read
    w.finish=track_finish
    w.show_all()
    w.refresh()
    until(started.is_set)
    w.destroy()
    release.set()
    until(lambda: finished)
    assert finished==[None] and w.closed and not w.prompt and w.previous is None
    assert not GLib.MainContext.default().find_source_by_id(w.refresh_id)
    assert not adapter.sent
print('GTK_SMOKE_OK',Gdk.Display.get_default().__class__.__name__)
