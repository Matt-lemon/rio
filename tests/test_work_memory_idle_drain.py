"""Non-operating, deterministic scheduler checks for idle publication."""
from core.execution.engine import Task
from core.execution.store import Store
import work_memory as wm

SESSION = 'a' * 32


def fixtures(store, task, count):
    for n in range(count):
        row = task.submit(SESSION, f'합성 작업 {n} 수정해줘')
        task.finish(store.claim_task(row['id']), 'COMPLETED', '합성 완료')


def test_idle_progress_without_clock_advance_and_idle_throttle(tmp_path):
    store = Store(tmp_path / 'state', project='rio')
    try:
        task = Task(store, monotonic=lambda: 10.0)
        fixtures(store, task, 4)
        for _ in range(4):
            assert task.work_memory_tick()['processed'] == 1
        assert task.work_memory_tick()['processed'] == 0
        assert task.work_memory_tick() is None
        assert len(store.rows('SELECT * FROM work_memory_v1')) == 4
        assert task.work_memory_tick(force=True)['processed'] == 0
    finally:
        store.close()


def test_force_keeps_single_publication(tmp_path):
    store = Store(tmp_path / 'state', project='rio')
    try:
        task = Task(store, monotonic=lambda: 10.0)
        fixtures(store, task, 3)
        assert task.work_memory_tick(force=True)['processed'] == 1
        assert task.work_memory_tick() is None
        assert len(store.rows('SELECT * FROM work_memory_v1')) == 1
    finally:
        store.close()


def test_foreground_checked_between_each_idle_publication(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state', project='rio')
    try:
        task = Task(store, monotonic=lambda: 10.0)
        fixtures(store, task, 3)
        original = wm.process_pending
        events = []
        def pending(*args, **kwargs):
            result = original(*args, **kwargs)
            events.append('published')
            if len(events) == 1:
                task.submit(SESSION, '우선 작업')
            return result
        def run(ident):
            events.append('foreground')
            task.stopping.set()
        monkeypatch.setattr(wm, 'process_pending', pending)
        monkeypatch.setattr(task, 'run', run)
        task.loop()
        assert events == ['published', 'foreground']
        assert len(store.rows('SELECT * FROM work_memory_v1')) == 1
    finally:
        store.close()


def test_failed_receipt_defers_without_blocking_next(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state', project='rio')
    try:
        task = Task(store, monotonic=lambda: 10.0)
        fixtures(store, task, 2)
        bad = store.rows('SELECT task_id FROM work_memory_outbox_v1 ORDER BY event_seq')[0]['task_id']
        original = wm.build_candidate
        def build(store, **kwargs):
            if kwargs['task_id'] == bad:
                raise ValueError('synthetic failure')
            return original(store, **kwargs)
        monkeypatch.setattr(wm, 'build_candidate', build)
        result = task.work_memory_tick()
        assert result['processed'] == 0 and len(result['failed']) == 1
        assert task.work_memory_tick()['processed'] == 1
        assert task.work_memory_tick()['processed'] == 0
        assert task.work_memory_tick() is None
        row = store.row('SELECT state, attempt_count, next_attempt FROM work_memory_outbox_v1 WHERE task_id=?', (bad,))
        assert row['state'] == 'PENDING' and row['attempt_count'] == 1 and row['next_attempt'] > store.clock()
    finally:
        store.close()


def test_unexpected_error_preserves_backoff(tmp_path, monkeypatch):
    store = Store(tmp_path / 'state', project='rio')
    try:
        now = [10.0]
        task = Task(store, monotonic=lambda: now[0])
        fixtures(store, task, 2)
        original = wm.process_pending
        def failing(*args, **kwargs):
            raise RuntimeError('synthetic failure')
        monkeypatch.setattr(wm, 'process_pending', failing)
        assert task.work_memory_tick() is None
        now[0] += 29.9
        assert task.work_memory_tick() is None
        monkeypatch.setattr(wm, 'process_pending', original)
        now[0] += .1
        assert task.work_memory_tick()['processed'] == 1
        task.stopping.set()
        assert task.work_memory_tick() is None
        assert len(store.rows('SELECT * FROM work_memory_v1')) == 1
    finally:
        store.close()
