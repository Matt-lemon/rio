"""Independent local Core policy. No NAS/operator Bridge or machine adapters."""
from .catalog import Catalog
from .engine import Task
from .types import ToolResult, fingerprint, spec


LOCAL_TOOL = 'core.status'
LOCAL_MESSAGE = '독립 Core가 이 로컬 원장으로 응답하고 있어.'
NO_ROUTE = '이 독립 Core에는 모델·원격 도구가 연결되지 않았어. 로컬 상태는 /core status로 확인해.'


def _clarify(*args):
    return {'kind': 'clarify', 'question': NO_ROUTE}


class LocalCatalog(Catalog):
    def list(self, search='', *, planner=False):
        tool = spec(LOCAL_TOOL, '독립 Core의 로컬 응답을 확인한다.', 'read')
        if search.casefold() not in (tool['name'] + ' ' + tool['description']).casefold():
            return []
        return [{**tool, 'revision': fingerprint(tool)}]

    def resolve(self, text, browser):
        if text.strip() in {'/core status', '/status core'}:
            return {'kind': 'tool', 'name': LOCAL_TOOL, 'arguments': {}, 'explicit': True}
        return _clarify()


class LocalAdapters:
    themis = False

    def call(self, name, args, key, browser):
        if name != LOCAL_TOOL or args != {}:
            return ToolResult('REJECTED', NO_ROUTE, request_id=key)
        return ToolResult('OBSERVED', LOCAL_MESSAGE, {'persistent_tasks': True}, key, 'OBSERVED')

    def status(self, name, args, key):
        # A pre-existing unresolved call is not evidence of execution even
        # if this independent Core could now run a similar command.
        return ToolResult('UNKNOWN', '기존 결과가 미확정이야. 같은 요청은 다시 보내지 않을게.', request_id=key)


def local_task(store, *, ready_idle_publication=False, pace_legacy_audit=False):
    return Task(store, catalog=LocalCatalog(provider=dict), adapters=LocalAdapters(),
                planner=_clarify, selector=_clarify, responder=lambda *args: NO_ROUTE,
                ready_idle_publication=ready_idle_publication, pace_legacy_audit=pace_legacy_audit)
