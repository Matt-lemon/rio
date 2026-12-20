"""Interrupt the disposable Bridge with an open GTK prompt and lose a decision reply."""
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from test_themis_faults import disposable
from test_themis_ipc import launch
from themis_gtk_delivery import wait_for
from core.execution.themis_gtk import Inbox, Gdk, GLib, RESULTS


def exercise(r):
    r.start('saved')
    window=Inbox(r.desktop,preview=True)
    try:
        r.submit()
        window.show_all()
        window.refresh()
        def ready():
            return window.prompt and window.prompt.approve.get_sensitive() and not window.busy
        wait_for(ready)
        item=window.prompt.item
        r.kill('broker')
        window.refresh()
        wait_for(lambda:not window.online and not window.busy and not window.prompt)
        assert not window.stack.get_sensitive() and not r.sent()
        r.broker=launch(r.root,desktop=True)
        window.refresh()
        wait_for(lambda:window.online and not window.busy)
        assert not r.sent() and window.previous['pending']==[item]
        assert window.prompt, 'PENDING_PROMPT_LOST_ON_RECONNECT'
        assert '연결할 수 없어요' not in window.notice.get_text()
        wait_for(ready)
        assert window.prompt.item==item and not window.prompt.remember.get_visible()
        stale=window.prompt
        locked=r.root/'locked'
        locked.touch()
        # Let the ordinary two-second timer handle both transitions.
        wait_for(lambda:not window.online and not window.busy and not window.prompt)
        assert not GLib.MainContext.default().find_source_by_id(stale.timer)
        locked.unlink()
        wait_for(ready)
        assert window.prompt is not stale and window.prompt.item==item
        assert window.prompt.second is None and not window.prompt.remember.get_active()
        stale.choose(True)
        assert not window.sending and not r.sent()
        # Explicit dismissal is different. Unlock must not nag or issue a proof.
        window.prompt.close()
        wait_for(lambda:not window.prompt)
        locked.touch()
        window.refresh()
        wait_for(lambda:not window.busy and not window.online)
        locked.unlink()
        window.refresh()
        wait_for(lambda:not window.busy and window.online)
        assert not window.prompt and window.previous['pending']==[item]
        assert not r.sent()
        window.pages['pending'].get_children()[0].get_children()[-1].clicked()
        wait_for(ready)
        r.operator.timeout=.4
        button=window.prompt.approve
        button.clicked()
        button.clicked()
        wait_for(lambda:not window.online and not window.busy)
        assert RESULTS['UNKNOWN'] in window.notice.get_text()
        r.wait_for_hold()
        assert r.sent()==[r.key]
        r.operator.timeout=3
        (r.root/'release').touch()
        window.refresh()
        wait_for(lambda:window.online and not window.busy and not window.prompt)
        assert window.previous['pending']==[] and window.previous['recent'][0]['outcome']=='OBSERVED'
        assert r.rows('private',"SELECT COUNT(*) FROM themis_events WHERE kind='USER_CONFIRMED'")==[(1,)]
        r.check_result('COMPLETED','RESULT_CONFIRMED',1)
        print('GTK_FAULT_OK',Gdk.Display.get_default().__class__.__name__,
              'reopened_after_unlock=1 reopened_after_dismiss=0 stale_click=0 double_click=1 lost_reply=1 replay=0')
    finally:
        window.destroy()


if __name__=='__main__':
    with pytest.MonkeyPatch.context() as env, disposable(env) as temporary:
        exercise(temporary)
