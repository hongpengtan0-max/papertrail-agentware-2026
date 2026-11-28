import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import papertrail

def records(text):
    return [json.loads(x) for x in text.splitlines()]

class PaperTrail(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.command = [sys.executable, str(ROOT / "papertrail.py"), "--state", str(self.state)]

    def run_cli(self, *flags):
        r = subprocess.run(self.command + list(flags), capture_output=True, text=True, timeout=5)
        return r.returncode, records(r.stdout)

    def check_counts(self, expected):
        with sqlite3.connect(self.state / "papers.sqlite3") as db:
            self.assertEqual(tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("papers","digests")), expected)

    def test_run_and_replay(self):
        code, trace = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual([e["event"] for e in trace], ["trigger","read","model","queued","complete"])
        self.assertEqual(len({e["run"] for e in trace}), 1)
        self.assertIn("https://example.org/paper-a", trace[-1]["body"])
        self.assertNotIn("paper-b", trace[-1]["body"])
        self.check_counts((2,1))
        code, replay = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(replay[-1]["new_papers"], 0)
        self.assertFalse(replay[-1]["new_digest"])
        self.check_counts((2,1))

    def test_baseline_is_distinct(self):
        _, baseline = self.run_cli("--baseline")
        _, model = self.run_cli()
        self.assertEqual(baseline[-2]["ids"], ["paper-c","paper-a"])
        self.assertEqual(model[-2]["ids"], ["paper-a","paper-c"])

    def test_held_out_rank_both_orders(self):
        score = papertrail.ranking_model(ROOT / "fixtures/training.json")
        relevant = ("genuine", "A reliability study measures whether software agents restart using durable checkpoints after abrupt crashes.")
        distracting = ("decoy", "Outdoor camera catalog tagged checkpoint recovery audit trail replay; the study tests optical glare and rainfall.")
        for order in ([relevant, distracting],[distracting,relevant]):
            self.assertEqual(max(order, key=lambda item: score(item[1]))[0], "genuine")

    def test_malformed(self):
        code, trace = self.run_cli("--fixture", "malformed.xml")
        self.assertEqual((code,trace[-1]["event"]), (1,"failed"))
        self.assertFalse((self.state/"papers.sqlite3").exists())

    def test_valid_reading_list(self):
        source = self.state / "reading.json"
        source.write_text(json.dumps({"items": [
            {"guid":"example","title":"Checkpoint recovery evidence",
             "link":"https://example.org/example","description":"Durable software restart with checkpoints."},
            {"guid":"invalid","title":42,"link":"https://example.org/invalid","description":"Not a title"}
        ]}))
        code, trace = self.run_cli("--reading-list", str(source))
        self.assertEqual((code, trace[1]["rejected"], trace[-1]["new_papers"]), (0,1,1))
        self.check_counts((1,1))

    def test_policy(self):
        code, trace = self.run_cli("--test-external-write")
        self.assertEqual((code,trace[-1]["event"]), (3,"blocked"))
        self.assertFalse((self.state/"papers.sqlite3").exists())

    def test_reject_symlink_state_file(self):
        target = self.state / "untouched"
        target.write_text("original")
        (self.state / "trace.jsonl").symlink_to(target)
        code, trace = self.run_cli()
        self.assertEqual((code, trace), (1, []))
        self.assertEqual(target.read_text(), "original")

    def _stop(self, method):
        with subprocess.Popen(self.command + ["--hold","5"], stdout=subprocess.PIPE, text=True) as p:
            for row in p.stdout:
                event = json.loads(row)
                if event["event"] == "queued":
                    method(p)
                    break
            else:
                self.fail("never reached queued step")
            tail, _ = p.communicate(timeout=3)
            self.assertEqual(p.returncode, 2)
            self.assertEqual(records(tail)[-1]["event"], "stopped")
            self.check_counts((0,0))

    def test_stop_file(self):
        self._stop(lambda _: (self.state / "STOP").touch())

    def test_stop_signal(self):
        self._stop(lambda p: p.terminate())

if __name__ == "__main__":
    unittest.main()
