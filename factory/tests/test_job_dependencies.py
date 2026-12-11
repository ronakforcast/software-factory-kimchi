import contextlib
import importlib.machinery
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock


JOB_PATH = Path(__file__).resolve().parents[1] / "bin" / "job"
LOADER = importlib.machinery.SourceFileLoader("factory_job", str(JOB_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
job = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(job)


def issue(number, body="", title=None):
    return {"number": number, "title": title or f"Issue {number}", "body": body,
            "labels": [], "createdAt": None}


def factory_job(number, stage, job_id=None, pr=None):
    return {
        "id": job_id or f"{number:03d}-job",
        "issue": number,
        "stage": stage,
        "round": 1,
        "pr": pr,
    }


class DependencyTestCase(unittest.TestCase):
    def run_queue(self, issues, jobs=(), states=None, fetched=None, concurrency=8):
        states = states or {}
        fetched = fetched or {}

        def fetch(number):
            if number in fetched:
                return fetched[number]
            return {"number": number, "state": states.get(number, "OPEN"), "comments": []}

        output = io.StringIO()
        with mock.patch.object(job, "all_jobs", return_value=list(jobs)), \
                mock.patch.object(job, "gh_json", return_value=issues), \
                mock.patch.object(job, "load_priority_scores", return_value={}), \
                mock.patch.object(job, "fetch_issue", side_effect=fetch) as fetch_mock, \
                mock.patch.object(job, "operator", return_value="factory"), \
                mock.patch.object(job, "CONCURRENCY", concurrency), \
                contextlib.redirect_stdout(output):
            job.cmd_queue()
        rows = [line.split("\t") for line in output.getvalue().splitlines()]
        self.assertTrue(all(len(row) == 6 for row in rows))
        self.assertTrue(all(row[4] == "-" for row in rows if row[0] != "new"))
        return rows, fetch_mock

    def run_create(self, number, target, issues, jobs=(), states=None):
        states = states or {}

        def fetch(n):
            if n == number:
                return target
            return {"number": n, "state": states.get(n, "OPEN")}

        jobs_path = mock.Mock()
        jobs_path.iterdir.return_value = []
        directory = mock.MagicMock()
        output = io.StringIO()
        errors = io.StringIO()
        with mock.patch.object(job, "all_jobs", return_value=list(jobs)), \
                mock.patch.object(job, "require_slot"), \
                mock.patch.object(job, "fetch_issue", side_effect=fetch), \
                mock.patch.object(job, "gh_json", return_value=issues), \
                mock.patch.object(job, "JOBS", jobs_path), \
                mock.patch.object(job, "job_dir", return_value=directory), \
                mock.patch.object(job, "write_issue_md") as write_snapshot, \
                mock.patch.object(job, "save") as save, \
                mock.patch.object(job, "now", return_value="2026-01-01T00:00:00Z"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                job.cmd_create(number)
            except SystemExit as error:
                return error.code, errors.getvalue(), jobs_path, directory, write_snapshot, save
        return 0, output.getvalue(), jobs_path, directory, write_snapshot, save


class ParserTests(unittest.TestCase):
    def test_multiple_lines_case_whitespace_duplicates_and_order(self):
        body = "depends on: #3, #5\nDEPENDS ON: #8\ndepends on: #3, #8"
        self.assertEqual(job.parse_dependencies(body), [3, 5, 8])

    def test_lookalikes_and_malformed_entries_are_ignored(self):
        body = (
            " Depends on: #1\nNot Depends on: #2\nxDepends on: #3\n"
            "Depends on: #4, nope, owner/repo#5, #six, ##6, #7 trailing, #8\n"
            "Text #9 is not a declaration. https://example.test/issues/10"
        )
        self.assertEqual(job.parse_dependencies(body), [4, 8])

    def test_empty_malformed_and_arbitrary_text_terminate(self):
        for body in (None, "", "Depends on:\nDepends on: words, #\nplain prose", "#1"):
            self.assertEqual(job.parse_dependencies(body), [])


class EvaluationTests(DependencyTestCase):
    def test_every_completion_rule_and_conservative_lookup(self):
        target = issue(10, "Depends on: #1, #2, #3, #4, #5")
        jobs = {
            1: factory_job(1, "merged"),
            2: factory_job(2, "build"),
            3: factory_job(3, "rejected"),
        }
        evaluator = job.DependencyEvaluator([target], jobs)
        with mock.patch.object(job, "fetch_issue", side_effect=[
                {"state": "CLOSED"}, {"state": "OPEN"}]) as fetch:
            self.assertEqual(evaluator.hold_note(target), "waiting on #2, #3 (rejected), #5")
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [4, 5])

    def test_missing_issue_fails_closed_and_lookups_are_cached(self):
        target = issue(10, "Depends on: #3, #5")
        evaluator = job.DependencyEvaluator([target], {})
        with mock.patch.object(job, "fetch_issue", side_effect=job.Refused("missing")) as fetch:
            self.assertEqual(evaluator.hold_note(target), "waiting on #3, #5")
            self.assertEqual(evaluator.hold_note(target), "waiting on #3, #5")
        self.assertEqual(fetch.call_count, 2)

    def test_graph_ignores_dependencies_on_existing_jobs(self):
        issues = [issue(10, "Depends on: #12"), issue(12, "Depends on: #10")]
        graph = job.dependency_graph(issues, {12: factory_job(12, "build")})
        self.assertEqual(graph, {10: []})


class QueueTests(DependencyTestCase):
    def test_open_and_rejected_blockers_hold_and_rejection_still_blocks(self):
        target = issue(10, "Depends on: #3, #5")
        rejected = factory_job(5, "rejected")
        rows, _ = self.run_queue([target, issue(3)], [rejected])
        self.assertIn(["hold", "10", "-", "-", "-", "waiting on #3, #5 (rejected)"], rows)
        self.assertFalse(any(row[0] in {"new", "resume"} and row[1] == "10" for row in rows))

        rows, _ = self.run_queue([target], [factory_job(3, "merged"), rejected])
        self.assertIn(["hold", "10", "-", "-", "-", "waiting on #5 (rejected)"], rows)

    def test_merged_and_closed_release_to_new_or_concurrency_hold(self):
        target = issue(10, "Depends on: #3, #5")
        jobs = [factory_job(3, "merged")]
        rows, _ = self.run_queue([target], jobs, states={5: "CLOSED"})
        self.assertIn(["new", "10", "-", "-", "p2", "Issue 10 — oldest first"], rows)

        rows, _ = self.run_queue(
            [target], jobs + [factory_job(20, "build")], states={5: "CLOSED"}, concurrency=1)
        self.assertIn(["hold", "10", "-", "-", "-", "concurrency 1 reached"], rows)

    def test_full_queue_does_not_replace_dependency_notes(self):
        rows, _ = self.run_queue(
            [issue(10), issue(11, "Depends on: #99")],
            [factory_job(20, "build")], concurrency=1)
        self.assertIn(["hold", "10", "-", "-", "-", "concurrency 1 reached"], rows)
        self.assertIn(["hold", "11", "-", "-", "-", "waiting on #99"], rows)

    def test_dependency_holds_do_not_consume_slots_in_either_order(self):
        for blocked, unblocked in ((11, 10), (9, 10)):
            with self.subTest(blocked=blocked):
                rows, _ = self.run_queue(
                    [issue(blocked, "Depends on: #99"), issue(unblocked)], concurrency=1)
                self.assertIn(["new", str(unblocked), "-", "-", "p2", f"Issue {unblocked} — oldest first"], rows)
                self.assertIn(["hold", str(blocked), "-", "-", "-", "waiting on #99"], rows)

    def test_running_job_and_extra_dependency_holds_preserve_concurrency(self):
        rows, _ = self.run_queue(
            [issue(1), issue(10), issue(11, "Depends on: #98"), issue(12, "Depends on: #99")],
            [factory_job(1, "build")], concurrency=1)
        self.assertIn(["resume", "1", "001-job", "build", "-", "round 1"], rows)
        self.assertIn(["hold", "10", "-", "-", "-", "concurrency 1 reached"], rows)
        self.assertIn(["hold", "11", "-", "-", "-", "waiting on #98"], rows)
        self.assertIn(["hold", "12", "-", "-", "-", "waiting on #99"], rows)

    def test_two_node_and_self_cycles_have_closed_paths(self):
        rows, _ = self.run_queue([
            issue(10, "Depends on: #12"), issue(12, "Depends on: #10"),
            issue(30, "Depends on: #30"),
        ])
        notes = {row[1]: row[5] for row in rows}
        self.assertEqual(notes["10"], "circular dependency: #10 → #12 → #10")
        self.assertEqual(notes["12"], "circular dependency: #12 → #10 → #12")
        self.assertEqual(notes["30"], "circular dependency: #30 → #30")
        self.assertTrue(all(row[0] == "hold" for row in rows))

    def test_interconnected_cycles_hold_every_member_but_not_downstream(self):
        rows, _ = self.run_queue([
            issue(1, "Depends on: #2"), issue(2, "Depends on: #1, #3"),
            issue(3, "Depends on: #1, #4"), issue(4, "Depends on: #3"),
            issue(5, "Depends on: #1"),
        ])
        by_issue = {row[1]: row for row in rows}
        for number in ("1", "2", "3", "4"):
            self.assertEqual(by_issue[number][0], "hold")
            self.assertTrue(by_issue[number][5].startswith("circular dependency: #"))
            path = by_issue[number][5].split(": ", 1)[1]
            self.assertEqual(path.split(" → ")[0], path.split(" → ")[-1])
        self.assertEqual(by_issue["5"][5], "waiting on #1")

    def test_no_and_malformed_declarations_terminate_and_start(self):
        rows, _ = self.run_queue([issue(10), issue(11, "Depends on: nope, #")])
        self.assertEqual([row[0] for row in rows], ["new", "new"])

    def test_existing_jobs_ignore_later_unmet_or_cyclic_declarations(self):
        issues = [
            issue(10, "Depends on: #12"), issue(12, "Depends on: #10"),
            issue(11, "Depends on: #11"),
        ]
        replied = issue(11)
        replied.update({
            "author": {"login": "author"},
            "comments": [
                {"body": job.MARKER + "question", "author": {"login": "factory"}, "createdAt": "1"},
                {"body": "answer", "author": {"login": "author"}, "createdAt": "2"},
            ],
        })
        rows, _ = self.run_queue(
            issues, [factory_job(10, "build"), factory_job(11, "needs-info")],
            fetched={11: replied})
        self.assertIn(["resume", "10", "010-job", "build", "-", "round 1"], rows)
        self.assertIn(["resume", "11", "011-job", "needs-info", "-", "author replied"], rows)

    def test_merged_blocker_releases_on_next_queue_without_intermediate_state(self):
        target = issue(10, "Depends on: #3")
        rows, _ = self.run_queue([target, issue(3)], [factory_job(3, "build")])
        self.assertIn(["resume", "3", "003-job", "build", "-", "round 1"], rows)
        self.assertIn(["hold", "10", "-", "-", "-", "waiting on #3"], rows)
        rows, _ = self.run_queue([target], [factory_job(3, "merged")])
        self.assertEqual(rows, [["new", "10", "-", "-", "p2", "Issue 10 — oldest first"]])

    def test_closed_jobless_blocker_releases_but_rejected_closed_does_not(self):
        target = issue(10, "Depends on: #3")
        rows, _ = self.run_queue([target], states={3: "CLOSED"})
        self.assertEqual(rows[0][0], "new")
        rows, fetch = self.run_queue([target], [factory_job(3, "rejected")], states={3: "CLOSED"})
        self.assertEqual(rows, [["hold", "10", "-", "-", "-", "waiting on #3 (rejected)"]])
        fetch.assert_not_called()


class CreateTests(DependencyTestCase):
    def target(self, body):
        return {
            **issue(10, body, "Dependency chains"),
            "state": "OPEN",
            "labels": [{"name": job.LABELS["queue"]}],
            "url": "https://example.test/issues/10",
        }

    def test_create_refuses_open_and_rejected_blockers_before_files(self):
        target = self.target("Depends on: #3, #5")
        code, message, jobs_path, directory, snapshot, save = self.run_create(
            10, target, [target, issue(3)], [factory_job(5, "rejected")])
        self.assertNotEqual(code, 0)
        self.assertIn("waiting on #3, #5 (rejected)", message)
        jobs_path.mkdir.assert_not_called()
        directory.mkdir.assert_not_called()
        snapshot.assert_not_called()
        save.assert_not_called()

    def test_create_refuses_cycle_with_closed_path(self):
        target = self.target("Depends on: #12")
        other = issue(12, "Depends on: #10")
        code, message, jobs_path, directory, snapshot, save = self.run_create(
            10, target, [target, other])
        self.assertNotEqual(code, 0)
        self.assertIn("circular dependency: #10 → #12 → #10", message)
        jobs_path.mkdir.assert_not_called()
        directory.mkdir.assert_not_called()
        snapshot.assert_not_called()
        save.assert_not_called()

    def test_create_succeeds_when_all_dependencies_are_satisfied(self):
        target = self.target("Depends on: #3, #5")
        code, output, jobs_path, directory, snapshot, save = self.run_create(
            10, target, [target], [factory_job(3, "merged")], states={5: "CLOSED"})
        self.assertEqual(code, 0)
        self.assertIn("001-dependency-chains", output)
        jobs_path.mkdir.assert_called_once_with(parents=True, exist_ok=True)
        directory.mkdir.assert_called_once_with()
        snapshot.assert_called_once()
        saved = save.call_args.args[0]
        self.assertEqual(saved["stage"], "intake")
        self.assertEqual(saved["priority"], {"rank": 2, "source": None})
        self.assertNotIn("dependencies", saved)


if __name__ == "__main__":
    unittest.main()
