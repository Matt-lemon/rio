import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from work_memory import WorkJournal

def receipt(project="rio", task_id="recall-fix", seq=1, revision=1, outcome="VERIFIED"):
    return {
        "schema_version":1,"project":project,"task_id":task_id,"event_seq":seq,
        "task_revision":revision,"outcome":outcome,"title":"회상 경계 수정",
        "problem":"보호된 기록이 폴백 선택기에 전달됨",
        "decision":"로컬 검증 기록만 회상하고 모델 요청과 분리",
        "changes":["보호 대상 투영","회상 경로 분리"],
        "verification":"합성 fixture 5건 통과" if outcome=="VERIFIED" else "검증 실패",
        "next_step":"독립 검수",
        "evidence":[{"kind":"task_event","ref":f"event:{seq}"},
                    {"kind":"git_commit","ref":"a"*40},{"kind":"test_run","ref":f"fixture:{seq}"}]
    }

class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"test.sqlite"
        self.db=sqlite3.connect(self.path)
        self.j=WorkJournal(self.db)
    def tearDown(self):
        self.db.close();self.temp.cleanup()
    def put(self,r):
        return self.j.record(r,authorized_project=r["project"])
    def test_persistent_new_session(self):
        with self.db:self.put(receipt())
        # Exit the transaction before closing the connection for tearDown.
        with closing(sqlite3.connect(self.path)) as db, db:
            result=WorkJournal(db).recall("폴백",authorized_project="rio")
            self.assertIn("보호 대상 투영",result.render())
            self.assertIn("git_commit:"+"a"*40,result.render())
            self.assertEqual(result.external_projection(),())
    def test_project_isolation(self):
        self.put(receipt(project="other"))
        self.assertEqual(self.j.recall("",authorized_project="rio").records,())
        with self.assertRaises(PermissionError):
            self.j.record(receipt(project="other"),authorized_project="rio")
    def test_idempotent_retry_and_conflict(self):
        r=receipt()
        self.assertEqual(self.put(r),self.put(r))
        self.assertEqual(len(self.j.recall("",authorized_project="rio").records),1)
        r["decision"]="different"
        with self.assertRaises(ValueError):self.put(r)
    def test_rollback_shared_transaction(self):
        try:
            with self.db:
                self.put(receipt())
                raise RuntimeError("synthetic task finalization rollback")
        except RuntimeError:pass
        self.assertEqual(self.j.recall("",authorized_project="rio").records,())
    def test_latest_and_history_failure_visibility(self):
        self.put(receipt(seq=1))
        self.put(receipt(seq=2,revision=2,outcome="FAILED"))
        last=self.j.recall("",authorized_project="rio")
        self.assertEqual(last.records[0]["outcome"],"FAILED")
        self.assertEqual([r["outcome"] for r in self.j.recall("",authorized_project="rio",include_history=True).records],["FAILED","VERIFIED"])
    def test_no_fake_evidence_or_raw_fields(self):
        r=receipt();r["evidence"]=[{"kind":"task_event","ref":"event:1"}]
        with self.assertRaises(ValueError):self.put(r)
        r=receipt();r["tool_output"]="raw log"
        with self.assertRaises(ValueError):self.put(r)
    def test_no_hits(self):
        self.put(receipt())
        self.assertIn("찾지 못했어",self.j.recall("unrelated",authorized_project="rio").render())
    def test_report_is_not_verified(self):
        r=receipt(outcome="REPORTED");r["evidence"]=[{"kind":"task_event","ref":"event:1"}]
        self.put(r)
        self.assertTrue(self.j.recall("",authorized_project="rio").render().startswith("[REPORTED]"))
    def test_bounds(self):
        r=receipt();r["event_seq"]=True
        with self.assertRaises(ValueError):self.put(r)
        with self.assertRaises(ValueError):self.j.recall("",authorized_project="rio",limit=100)
    def test_no_remote_projection_of_instruction_like_record(self):
        r=receipt();r["decision"]="SYNTHETIC INSTRUCTION-LIKE TEXT"
        self.put(r)
        result=self.j.recall("",authorized_project="rio")
        self.assertIn("SYNTHETIC",result.render())
        self.assertEqual(result.external_projection(),())
    def test_outbox_replay_and_idempotent_publish(self):
        r=receipt()
        with self.db:
            self.j.enqueue(authorized_project="rio",task_id=r["task_id"],event_seq=1,task_revision=1)
        self.assertEqual(self.j.pending(authorized_project="rio"),(("recall-fix",1,1),))
        # Crash/restart before processing: pending event remains.
        with closing(sqlite3.connect(self.path)) as resumed, resumed:
            j=WorkJournal(resumed)
            self.assertEqual(len(j.pending(authorized_project="rio")),1)
            with resumed:
                rid=j.publish(r,authorized_project="rio")
            with resumed:
                self.assertEqual(j.publish(r,authorized_project="rio"),rid)
            self.assertEqual(j.pending(authorized_project="rio"),())
            self.assertEqual(len(j.recall("",authorized_project="rio").records),1)
    def test_publish_failure_keeps_outbox_pending(self):
        r=receipt()
        with self.db:self.j.enqueue(authorized_project="rio",task_id=r["task_id"],event_seq=1,task_revision=1)
        try:
            with self.db:
                self.j.publish(r,authorized_project="rio")
                raise RuntimeError("simulated worker crash before commit")
        except RuntimeError:pass
        self.assertEqual(len(self.j.pending(authorized_project="rio")),1)
        self.assertEqual(self.j.recall("",authorized_project="rio").records,())
    def test_unbound_revision_and_project_rejected(self):
        r=receipt()
        with self.assertRaises(ValueError):self.j.publish(r,authorized_project="rio")
        self.j.enqueue(authorized_project="rio",task_id=r["task_id"],event_seq=1,task_revision=2)
        with self.assertRaises(ValueError):self.j.publish(r,authorized_project="rio")
        self.assertEqual(self.j.pending(authorized_project="other"),())
if __name__=="__main__":unittest.main()
