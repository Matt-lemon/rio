"""GTK 3 operator inbox. All I/O runs off the desktop thread."""
from datetime import datetime
import math
import pwd
import threading
import time

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
from gi.repository import Gdk, GLib, Gtk, Pango

from .themis_client import ERROR_MESSAGES
from .themis_desktop import coding_details, media_details
from .coding import NAME as CODING_JOB
from .media_commands import TOOLS as MEDIA_TOOLS
from .types import encoded

APP_NAME = '디케(Dike)'

NAMES = {
    CODING_JOB:'격리 코딩 작업',
    MEDIA_TOOLS['audio']:'로컬 WAV 음량 검사', MEDIA_TOOLS['screen']:'로컬 BMP 화면 경계 검사',
    MEDIA_TOOLS['repair']:'로컬 SRT 겹침 수정 사본 생성', MEDIA_TOOLS['verify']:'로컬 SRT 사본 재조회',
    'pc.wake':'메인 PC 켜기', 'pc.shutdown':'메인 PC 종료',
    'home.light':'조명', 'home.smartthings':'SmartThings 조명',
    'spotify.control':'음악', 'spotify.timer.cancel':'음악 정지 예약 취소',
    'spotify.timer.schedule':'음악 정지 예약', 'browser.open_url':'웹페이지 열기',
    'browser.open_result':'검색 결과 열기', 'browser.search':'브라우저 검색',
    'browser.back_results':'검색 결과로 돌아가기', 'browser.open_topic':'검색 후 열기',
    'legacy.home':'가전 명령', 'legacy.pc':'PC 명령', 'legacy.dubbing':'더빙 명령',
    'delete.sample':'연습 파일 영구 삭제',
}
VERBS = {'on':'켜기', 'off':'끄기', 'play':'재생', 'pause':'일시정지'}
RESULTS = {
    'DENIED':'거절했어요. 실행하지 않았어요.', 'OBSERVED':'도구가 관찰한 결과를 확인했어요.',
    'SUCCEEDED':'도구가 완료를 보고했어요.', 'SCHEDULED':'예약을 등록했어요.',
    'RETURNED':'도구에서 응답이 왔어요.', 'REJECTED':'실행이 차단됐어요.',
    'DISPATCHED':'전송됐어요. 결과를 기다리고 있어요.', 'FAILED':'실행에 실패했어요.',
    'ACCEPTED':'요청이 접수됐어요. 실행 결과는 아직 몰라요.',
    'UNKNOWN':'실행 결과를 확인할 수 없어요. 다시 보내지 않았어요.',
}
EVENTS = {
    'USER_DENIED':'거절', 'DENY_RULE_USED':'기억한 조건으로 거절', 'EXPIRED':'시간 만료',
    'SCOPE_CHANGED':'조건 변경으로 취소', 'RULE_REVOKED':'선택 삭제', 'RULE_CREATED':'승인 기억',
    'DENY_RULE_CREATED':'거절 기억', 'USER_CONFIRMED':'승인', 'RULE_USED':'기억한 조건으로 승인',
    'CLI_CONTROL_DISABLED':'연결에서 전원 제어를 허용하지 않아요.',
    'PC_TRANSPORT_UNAVAILABLE':'전원 연결을 확인할 수 없어요.',
}
ERRORS = {
    **ERROR_MESSAGES, 'DESKTOP_LOCKED':'NAS 화면을 잠금 해제하면 다시 확인할 수 있어요.',
    'DESKTOP_UNAVAILABLE':'NAS 로그인 상태를 확인할 수 없어요.',
    'DESKTOP_PEER_REQUIRED':f'등록된 NAS {APP_NAME} 앱으로 열어 주세요.',
    'THEMIS_RELEASE_CHANGED':'앱과 승인 서비스 버전이 달라요. 앱을 다시 열어 주세요.',
    'APPROVAL_FIELDS_FORBIDDEN':'승인 서비스가 이 앱 버전을 지원하지 않아요.',
    'APPROVAL_SESSION_MISMATCH':'다른 창에서 먼저 검토했어요. 요청을 다시 열어 주세요.',
    'APPROVAL_CHALLENGE_INVALID':'검토 정보가 바뀌었어요. 요청을 다시 열어 주세요.',
    'APPROVAL_CLOSED':'이미 처리된 요청이에요. 기록에서 확인해 주세요.',
    'APPROVAL_RULE_CONFLICT':'반대 선택을 기억하고 있어요. 기억한 선택을 먼저 지워 주세요.',
    'REVIEW_REDACTED':'실행 내용을 전부 표시할 수 없어 승인을 차단했어요.',
}
CSS = b"""
.themis-title { font-size: 18pt; font-weight: 700; }
.themis-heading { font-size: 12pt; font-weight: 600; }
.themis-note { opacity: .80; }
.themis-card { border: 1px solid alpha(@theme_fg_color,.13); border-radius: 12px;
               background-color: @theme_base_color; padding: 16px; }
.themis-accent { color: @theme_selected_bg_color; font-weight: 700; }
.themis-action { padding: 10px 20px; border-radius: 9px; font-weight: 600; }
"""


def title(name, args=None):
    name = NAMES.get(name, name.removeprefix('home.device.'))
    if args and set(args) <= {'target','action'} and args.get('action') in VERBS:
        return ' '.join(x for x in (args.get('target'),name,VERBS[args['action']]) if x)
    return name


def details(args):
    if args is None:
        return ERRORS['REVIEW_REDACTED']
    if not args or (set(args) <= {'target','action'} and args.get('action') in VERBS):
        return ''
    if set(args) == {'due','play'}:
        try:
            return datetime.fromtimestamp(args['due']).strftime('%Y년 %m월 %d일 %H시 %M분 %S초')+(
                ' 정지 · 지금 재생' if args['play'] else ' 정지')
        except (OverflowError, OSError, ValueError):
            return encoded(args)
    if len(args)==1:
        key, value = next(iter(args.items()))
        if key in ('url','query','command','index'):
            return {'url':'주소','query':'검색어','command':'명령','index':'결과 번호'}[key]+'  '+encoded(value)
    return encoded(args)


def username(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def origin(item):
    source = item['origin']
    if source['path']=='rio-main':
        return username(source['user_uid'])+'  ·  rio-main에서 직접 요청'
    return '리오가 전달한 요청  ·  요청자 신원 미확인'


def label(text, style=None):
    w = Gtk.Label(label=text, xalign=0)
    w.set_line_wrap(True)
    w.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    w.set_max_width_chars(42)
    if style:
        w.get_style_context().add_class('themis-'+style)
    return w


def box(horizontal=False, space=10):
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if horizontal else Gtk.Orientation.VERTICAL,
                   spacing=space)


def button(text, fn, primary=False):
    w = Gtk.Button(label=text)
    w.connect('clicked', lambda *_: fn())
    if primary:
        w.get_style_context().add_class('suggested-action')
    return w


def card():
    w = box(space=6)
    w.get_style_context().add_class('themis-card')
    return w


def key_escape(widget, event):
    if event.keyval == Gdk.KEY_Escape:
        widget.close()
        return True
    return False


class Prompt(Gtk.Window):
    def __init__(self, owner, item, second=None):
        super().__init__(title=APP_NAME+'  ·  '+('모의 요청' if owner.preview else '승인 요청'),
                         transient_for=owner, modal=True, resizable=False)
        self.owner, self.item, self.second = owner, item, second
        self.set_default_size(450, -1)
        self.set_position(Gtk.WindowPosition.CENTER_ON_PARENT)
        self.connect('key-press-event', key_escape)
        self.connect('destroy', owner.dismiss)
        body = box(space=14)
        body.set_border_width(24)
        self.add(body)
        top = box(True)
        top.add(label(('미리보기  ·  ' if owner.preview else '')+('마지막 확인' if second else '승인 요청'), 'accent'))
        self.clock = label('', 'note')
        top.pack_end(self.clock, False, False, 0)
        body.add(top)
        heading = title(item['title'], item['arguments'])
        body.add(label('메인 PC를 켤까요?' if item['title']=='pc.wake' else heading, 'title'))
        body.add(label(origin(item), 'note'))
        coding_review = item['title']==CODING_JOB and item['arguments'] is not None
        exact_review = coding_review or 'media_scope' in item
        extra = (coding_details(item) if coding_review else media_details(item) if 'media_scope' in item
                 else details(item['arguments']))
        if extra:
            area = Gtk.ScrolledWindow()
            area.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            area.set_max_content_height(240 if exact_review else 140)
            area.set_propagate_natural_height(True)
            execution = label(extra)
            if exact_review:
                execution.set_selectable(True)
            area.add(execution)
            body.add(area)
        if item['original']:
            original = label('요청 문구  “'+item['original']+'”', 'note')
            original.set_lines(2)
            original.set_ellipsize(Pango.EllipsizeMode.END)
            body.add(original)
        body.add(Gtk.Separator())
        self.remember = Gtk.CheckButton.new_with_label('이 선택을 항상 기억하기')
        if item['eligible'] and not second:
            body.add(self.remember)
            body.add(label('이 계정에서 직접 요청한 메인 PC 켜기만 기억해요.\n'
                           '‘기억한 선택’에서 언제든 지울 수 있어요.', 'note'))
        elif item['risk']=='reconfirm':
            body.add(label('한 번 더 승인하면 실행을 요청해요.' if second else
                           '중요한 작업이라 다음 화면에서 한 번 더 확인해요.'))
        else:
            body.add(label('이번 요청에만 적용돼요.', 'note'))
        actions = box(True)
        actions.set_homogeneous(True)
        self.reject = button('거절', lambda: self.choose(False))
        self.approve = button('다시 승인' if second else '승인', lambda: self.choose(True), True)
        for w in (self.reject, self.approve):
            w.get_style_context().add_class('themis-action')
            actions.add(w)
        body.add(actions)
        self.ready_at = time.monotonic() + (1 if second else .35)
        self.set_focus(None)
        self.tick()
        self.connect('destroy', lambda *_: GLib.source_remove(self.timer))
        self.timer = GLib.timeout_add(200, self.tick)

    def tick(self):
        remaining = math.ceil(self.item['expires']-self.owner.now())
        self.clock.set_text(f'{remaining}초 남음' if remaining>0 else '시간 만료')
        ready = remaining>0 and self.owner.online and not self.owner.sending and time.monotonic()>=self.ready_at
        self.approve.set_sensitive(ready and self.item['arguments'] is not None)
        self.reject.set_sensitive(ready)
        self.remember.set_sensitive(ready)
        return True

    def choose(self, approve):
        if self.owner.closed or self.owner.prompt is not self:
            return
        self.tick()
        if not (self.approve if approve else self.reject).get_sensitive():
            return
        remember = self.remember.get_active()
        self.destroy()
        self.owner.submit(lambda: self.owner.desktop.decide(self.item, approve, remember, self.second),
                          self.owner.result)


class Inbox(Gtk.Window):
    def __init__(self, desktop, *, preview=False, now=time.time):
        super().__init__(title=APP_NAME+'  ·  '+('미리보기' if preview else '리오'))
        self.desktop, self.preview, self.now = desktop, preview, now
        self.seen, self.prompt, self.previous = set(), None, None
        self.online = self.sending = self.busy = self.closed = False
        self.poll_failed = False
        self.generation = 0
        self.set_default_size(620, 520)
        self.set_size_request(420, 340)
        self.connect('destroy', self.stop)
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        root = box(space=14)
        root.set_border_width(22)
        self.add(root)
        heading = box(True)
        heading.add(label(APP_NAME, 'title'))
        self.connection = label('연결 중', 'note')
        heading.pack_end(self.connection, False, False, 0)
        root.add(heading)
        if preview:
            root.add(label('미리보기  ·  실제 기기와 운영 설정에 영향을 주지 않아요.', 'heading'))
        self.stack = Gtk.Stack()
        switcher = Gtk.StackSwitcher(stack=self.stack, homogeneous=True)
        root.add(switcher)
        self.notice = label('요청을 확인하고 있어요.', 'note')
        root.add(self.notice)
        root.pack_start(self.stack, True, True, 0)
        self.pages = {}
        for name, text in [('pending','요청함'),('rules','기억한 선택'),('recent','기록')]:
            area = Gtk.ScrolledWindow()
            area.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC)
            self.pages[name] = box()
            area.add(self.pages[name])
            self.stack.add_titled(area,name,text)
        self.refresh_id = GLib.timeout_add_seconds(2, self.refresh)

    def stop(self, *_):
        self.closed = True
        GLib.source_remove(self.refresh_id)
        if self.prompt:
            self.prompt.destroy()

    def refresh(self):
        if not self.busy and not self.closed:
            self.submit(self.desktop.poll, self.render, poll=True)
        return True

    def submit(self, job, done, poll=False):
        if self.closed or self.sending:
            return
        if not poll:
            self.sending = True
            self.stack.set_sensitive(False)
            self.notice.set_text('선택을 전달하고 있어요.')
        self.busy = True
        self.generation += 1
        generation = self.generation
        def work():
            try:
                value = job()
            except Exception as error:
                code = str(error) if isinstance(error,ValueError) else ''
                GLib.idle_add(self.finish, generation, poll, done, None, code)
            else:
                GLib.idle_add(self.finish, generation, poll, done, value, None)
        threading.Thread(target=work, daemon=True).start()

    def finish(self, generation, poll, done, value, error):
        if self.closed or generation != self.generation:
            return
        self.busy = self.sending = False
        if error is not None:
            self.online = False
            self.previous = None
            self.connection.set_text('연결 확인 필요')
            self.stack.set_sensitive(False)
            if self.prompt:
                # Only a prompt interrupted by a failed read may pop up again.
                # A user dismissal or a lost decision reply stays dismissed.
                if poll:
                    self.seen.discard(self.prompt.item['request_id'])
                self.prompt.destroy()
            self.poll_failed = poll
            self.notice.set_text(ERRORS.get(error, '연결할 수 없어요. 요청을 다시 보내지 않아요.' if poll
                                            else RESULTS['UNKNOWN']+' 기록을 확인해 주세요.'))
            return
        done(value)
        if not poll:
            self.refresh()

    def result(self, data):
        if 'reconfirm' in data:
            proof = data['reconfirm']
            self.notice.set_text('최종 확인을 기다리고 있어요.')
            self.open_item(proof['item'], proof)
        else:
            self.notice.set_text(ERRORS.get(data.get('code'),RESULTS.get(data['status'], RESULTS['UNKNOWN'])))

    def dismiss(self, w):
        if self.prompt is w:
            self.prompt = None

    def open_item(self, item, second=None):
        if self.prompt or not self.online or self.sending or self.now()>=item['expires']:
            return
        self.seen.add(item['request_id'])
        self.prompt = Prompt(self, item, second)
        self.prompt.show_all()

    def forget(self, rule):
        if self.sending or not self.online:
            return
        popup = Gtk.MessageDialog(transient_for=self, modal=True, text='이 선택을 지울까요?')
        popup.format_secondary_text('다음 요청부터 다시 물어봐요. 이미 보낸 요청에는 영향을 주지 않아요.')
        popup.add_buttons('취소', Gtk.ResponseType.CANCEL, '지우기', Gtk.ResponseType.OK)
        popup.set_default_response(Gtk.ResponseType.CANCEL)
        def respond(dialog, response):
            dialog.destroy()
            if response==Gtk.ResponseType.OK and self.online:
                self.submit(lambda: self.desktop.revoke(rule['id']),
                            lambda _: self.notice.set_text('기억한 선택을 지웠어요.'))
        popup.connect('response', respond)
        popup.show_all()

    def render(self, data):
        if self.poll_failed:
            self.poll_failed = False
            self.notice.set_text('다시 연결됐어요. 요청함과 기록을 확인해 주세요.')
        elif self.previous is None and self.notice.get_text()=='요청을 확인하고 있어요.':
            self.notice.set_text('창을 닫아도 승인되지 않아요. 만료 전까지 요청함에서 다시 열 수 있어요.')
        self.online = True
        self.stack.set_sensitive(True)
        pending = data['pending']
        self.connection.set_text(f'연결됨  ·  대기 {len(pending)}건')
        if data == self.previous:
            return
        self.previous = data
        self.seen.intersection_update(x['request_id'] for x in pending)
        if self.prompt and self.prompt.item not in pending:
            self.prompt.destroy()
            self.notice.set_text('요청이 만료되거나 다른 창에서 처리됐어요. 기록을 확인해 주세요.')
        for name, page in self.pages.items():
            for child in page.get_children():
                child.destroy()
            if not data[name]:
                page.add(label({'pending':'기다리는 요청이 없어요.', 'rules':'기억한 선택이 없어요.',
                                'recent':'처리한 요청이 없어요.'}[name]))
        for item in pending:
            tile = card()
            tile.add(label(title(item['title'],item['arguments']),'heading'))
            tile.add(label(origin(item),'note'))
            until = datetime.fromtimestamp(item['expires']).strftime('%H:%M:%S')
            tile.add(button(until+'까지 확인하기', lambda i=item: self.open_item(i)))
            self.pages['pending'].add(tile)
        for rule in data['rules']:
            tile = card()
            choice = '항상 승인' if rule['decision']=='allow' else '항상 거절'
            tile.add(label('메인 PC 켜기  ·  '+choice,'heading'))
            tile.add(label(username(rule['uid'])+'  ·  rio-main 직접 요청만  ·  '+(
                '등록 당시의 기기와 설정만' if rule['same_release'] else '이전 버전의 선택'), 'note'))
            tile.add(label(datetime.fromtimestamp(rule['created']).strftime('%Y년 %m월 %d일 %H:%M에 저장'), 'note'))
            tile.add(button('기억한 선택 지우기', lambda r=rule: self.forget(r)))
            self.pages['rules'].add(tile)
        for row in data['recent']:
            tile = card()
            when = datetime.fromtimestamp(row['created']).strftime('%m월 %d일 %H:%M:%S')
            tile.add(label(when+'  ·  '+('직접 요청' if row['path']=='rio-main' else '리오 전달'), 'note'))
            tile.add(label(title(row['name'],row.get('summary'))+'  ·  '+EVENTS.get(row['kind'],'처리 기록'),'heading'))
            if row['kind'] in ('USER_CONFIRMED','RULE_USED'):
                tile.add(label(RESULTS.get(row['outcome'],RESULTS['UNKNOWN'])))
            self.pages['recent'].add(tile)
        self.stack.show_all()
        for item in pending:
            if item['request_id'] not in self.seen and not self.prompt:
                self.open_item(item)
                break


def run(desktop, *, preview=False):
    GLib.set_application_name(APP_NAME)
    window = Inbox(desktop, preview=preview)
    window.connect('destroy', Gtk.main_quit)
    window.show_all()
    window.refresh()
    Gtk.main()
