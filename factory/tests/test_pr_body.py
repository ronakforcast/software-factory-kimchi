import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "bin" / "pr-body"
BASE = "origin/base"


class PrBodyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "worktree"
        self.repo.mkdir()
        self.job = root / "job folder"
        self.job.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "-q")
        self.git("config", "user.name", "PR Body Test")
        self.git("config", "user.email", "test@example.com")
        (self.repo / "unchanged.txt").write_text("unchanged\n")
        self.commit("Base")
        self.git("update-ref", f"refs/remotes/{BASE}", "HEAD")
        self.git("switch", "-q", "-c", "feature")
        self.spec = self.job / "spec.md"
        self.spec.write_text(
            "# Fixture spec\n\n> Issue #23: Test the generator\n\n"
            "## Summary\n- Preserve **the exact wording**.\n- Keep `make check` literal.\n\n"
            "## Context\nThis text must not leak into the body.\n",
            encoding="utf-8",
        )
        self.build = self.job / "build.md"
        self.build.write_text(
            "STATUS: READY\n\n## Validation\n- `make check`: passed locally.\n", encoding="utf-8"
        )

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True
        ).stdout

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-qm", message)

    def generate(self, *, base=BASE):
        return subprocess.run(
            [str(HELPER), "--job-dir", str(self.job), "--issue", "23", f"--base={base}"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )

    def body(self):
        result = self.generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_summary_follows_the_single_primary_issue_link_verbatim(self):
        body = self.body()
        self.assertTrue(body.startswith(
            "Closes #23\n\n## Summary\n- Preserve **the exact wording**.\n- Keep `make check` literal.\n\n"
        ), body)
        self.assertEqual(body.splitlines().count("Closes #23"), 1)
        self.assertNotIn("This text must not leak", body)

    def test_files_changed_uses_committed_three_dot_diff_and_keeps_rename_paths(self):
        for path in ("modified.txt", "deleted.txt", "old name.txt"):
            (self.repo / path).write_text(f"Original contents of {path}\n")
        self.commit("Shared branch point")
        fork_point = self.git("rev-parse", "HEAD").strip()

        self.git("switch", "-q", "--detach", fork_point)
        (self.repo / "base-only.txt").write_text("Not a branch change\n")
        self.commit("Base advanced separately")
        self.git("update-ref", f"refs/remotes/{BASE}", "HEAD")
        self.git("switch", "-q", "feature")

        (self.repo / "added.txt").write_text("New file\n")
        (self.repo / "modified.txt").write_text("Updated file\n")
        (self.repo / "deleted.txt").unlink()
        (self.repo / "old name.txt").rename(self.repo / "new name.txt")
        self.commit("Change four paths")
        (self.repo / "untracked.txt").touch()
        (self.repo / "staged.txt").touch()
        self.git("add", "staged.txt")
        (self.repo / "unchanged.txt").write_text("Unstaged change\n")
        self.git("config", "diff.relative", "true")

        body = self.body()
        _, files = body.split("\n## Files changed\n", 1)
        self.assertCountEqual(files.split("\n\n", 1)[0].splitlines(), [
            "- Added: `added.txt`",
            "- Modified: `modified.txt`",
            "- Deleted: `deleted.txt`",
            "- Renamed: `old name.txt` → `new name.txt`",
        ])
        self.assertEqual(self.git("status", "--porcelain"),
                         "A  staged.txt\n M unchanged.txt\n?? untracked.txt\n")

    def test_validation_copies_commands_results_and_notes_without_inferred_metrics(self):
        evidence = (
            "- `make check`: passed locally.\n- `make e2e`: failed; browser not installed.\n\n"
            "Note: only the CLI was exercised.\n\n```sh\n# Log excerpt\n## Validation\nmake check\n```"
        )
        self.build.write_text(f"## Validation\n{evidence}\n\n## Log\nPrior round notes.\n", encoding="utf-8")
        self.assertEqual(self.body().split("\n## Test coverage\n", 1)[1], evidence + "\n")

    def test_optional_spec_sections_and_only_explicit_related_references(self):
        base = self.spec.read_text(encoding="utf-8")
        self.spec.write_text(base + (
            "An unrelated reference to #40 in Context.\n\n"
            "## Related issues\n- #45\n- Fixes: org/repo#46\n"
            "- Resolves [prior issue](https://github.com/org/repo/issues/47)\n"
            "- Closes #23\nThis line has no issue reference.\n\n"
            "## Migration steps\n1. Run `factory migrate`.\n### Rollback\nRestore the prior state.\n\n"
            "## Breaking changes\n- The old flag has been removed.\n"
        ), encoding="utf-8")
        actual = self.body()
        self.assertEqual(actual.split("\n## Breaking changes\n", 1)[1], (
            "- The old flag has been removed.\n\n"
            "## Migration steps\n1. Run `factory migrate`.\n### Rollback\nRestore the prior state.\n\n"
            "## Related issues\n- #45\n- org/repo#46\n"
            "- [prior issue](https://github.com/org/repo/issues/47)\n- #23\n"
        ))
        self.assertEqual(actual.count("Closes #23"), 1)
        self.assertNotIn("#40", actual)

    def test_omits_absent_empty_or_negative_optional_sections(self):
        base = self.spec.read_text(encoding="utf-8")
        headings = ("Breaking changes", "Migration steps", "Related issues")
        for content in (None, "", "None.", "N/A", "- None.\n- N/A"):
            with self.subTest(content=content):
                optional = "" if content is None else "".join(
                    f"\n## {name}\n{content}\n" for name in headings
                )
                self.spec.write_text(base + optional, encoding="utf-8")
                actual = self.body()
                for name in (*headings, "Screenshots"):
                    self.assertNotIn(f"## {name}\n", actual)

    def test_screenshots_copy_web_images_and_link_to_committed_images_only(self):
        (self.repo / "docs").mkdir()
        (self.repo / "docs/screen dark.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        (self.repo / "docs/notes.txt").touch()
        (self.repo / "symlink.png").symlink_to("docs/screen dark.svg")
        self.commit("Add an existing screenshot")
        head = self.git("rev-parse", "HEAD").strip()
        (self.repo / "docs/screen dark.svg").unlink()
        (self.repo / "staged.png").touch()
        self.git("add", "staged.png")
        (self.repo / "untracked.png").touch()
        self.build.write_text(self.build.read_text(encoding="utf-8") + (
            "\n## Screenshots\n"
            '- ![Hosted preview](https://example.test/preview "Preview title")\n'
            "![Dark mode](<./docs/screen dark.svg>)\n"
            "![Staged](staged.png)\n![Untracked](untracked.png)\n![Local](file:///tmp/img.png)\n"
            "![Dot traversal](%2e%2e/img.png)\n![Text](docs/notes.txt)\n![Symlink](symlink.png)\n"
            "`![Inline code](https://example.test/code.png)`\n"
            "```md\n![Fenced example](https://example.test/example.png)\n```\n"
            "[Link, not an image](https://example.test/linked.png)\n"
        ), encoding="utf-8")
        screenshots = self.body().split("\n## Screenshots\n", 1)[1]
        self.assertEqual(screenshots, (
            '![Hosted preview](https://example.test/preview "Preview title")\n\n'
            f"![Dark mode](<../blob/{head}/docs/screen%20dark.svg?raw=true>)\n"
        ))

    def test_omits_screenshots_when_section_has_no_usable_image(self):
        self.build.write_text(self.build.read_text(encoding="utf-8") + (
            "\n## Screenshots\nPending capture.\n![Missing](missing.png)\n"
            "![Protocol-relative](//example.test/img.png)\n"
        ), encoding="utf-8")
        self.assertNotIn("## Screenshots", self.body())

    def test_regeneration_is_deterministic_and_uses_current_inputs(self):
        initial = self.body()
        self.assertEqual(self.body(), initial)
        self.spec.write_text("## Summary\n- New summary for round 2.\n", encoding="utf-8")
        self.build.write_text("## Validation\n- `make retry`: passed round 2.\n", encoding="utf-8")
        (self.repo / "round-two.txt").touch()
        self.commit("Address a review finding")
        self.assertEqual(self.body(), (
            "Closes #23\n\n## Summary\n- New summary for round 2.\n\n"
            "## Files changed\n- Added: `round-two.txt`\n\n"
            "## Test coverage\n- `make retry`: passed round 2.\n"
        ))

    def assert_failure(self, result, diagnostic):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(diagnostic, result.stderr)

    def test_missing_or_unusable_inputs_fail_without_a_partial_body(self):
        for path, heading in ((self.spec, "Summary"), (self.build, "Validation")):
            with self.subTest(path=path.name):
                saved = path.read_text(encoding="utf-8")
                path.unlink()
                self.assert_failure(self.generate(), path.name)
                path.write_text("# Missing section\n", encoding="utf-8")
                self.assert_failure(self.generate(), f"## {heading}")
                path.write_text(f"## {heading}\n \t\n", encoding="utf-8")
                self.assert_failure(self.generate(), f"## {heading}")
                path.write_text(saved, encoding="utf-8")
        self.assert_failure(self.generate(base="origin/nonexistent"), "origin/nonexistent")
        self.assert_failure(self.generate(base="--output=malicious"), "committed diff")

    def test_cli_requires_explicit_arguments_and_a_positive_issue_number(self):
        result = subprocess.run(
            [str(HELPER)], cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assert_failure(result, "the following arguments are required")
        result = subprocess.run(
            [str(HELPER), "--job-dir", str(self.job), "--issue", "0", "--base", BASE],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assert_failure(result, "positive GitHub issue number")


if __name__ == "__main__":
    unittest.main()
