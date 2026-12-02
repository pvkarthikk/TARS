"""Unit, CLI, and structural invariant tests for the TARS plugin."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import tars  # noqa: E402


class UrlNormalizationAndProjectIdTests(unittest.TestCase):
    def test_remote_variants_normalize_identically(self) -> None:
        variants = [
            "https://github.com/pvkarthikk/TARS",
            "https://github.com/pvkarthikk/TARS.git",
            "https://github.com/pvkarthikk/TARS/",
            "https://user@GitHub.com/pvkarthikk/TARS.git/",
            "https://user:token@github.com/pvkarthikk/TARS.git",
            "git@github.com:pvkarthikk/TARS.git",
            "git@GitHub.com:pvkarthikk/TARS",
            "ssh://git@GitHub.com/pvkarthikk/TARS.git",
            "ssh://git@GitHub.com:22/pvkarthikk/TARS.git/",
        ]
        normalized = {tars.normalize_remote_url(v) for v in variants}
        self.assertEqual(normalized, {"github.com/pvkarthikk/TARS"})

    def test_path_case_is_preserved_while_host_is_lowercased(self) -> None:
        self.assertEqual(
            tars.normalize_remote_url("HTTPS://GitHub.COM/OrgName/MyRepo.git"),
            "github.com/OrgName/MyRepo",
        )

    def test_compute_project_id_matches_across_remote_forms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "tars"
            repo.mkdir()
            id_https = tars.compute_project_id(
                repo, remote_url="https://github.com/pvkarthikk/TARS"
            )
            id_git = tars.compute_project_id(
                repo, remote_url="https://github.com/pvkarthikk/TARS.git/"
            )
            id_ssh = tars.compute_project_id(
                repo, remote_url="git@github.com:pvkarthikk/TARS.git"
            )
            self.assertEqual(id_https["project_id"], id_git["project_id"])
            self.assertEqual(id_https["project_id"], id_ssh["project_id"])
            self.assertRegex(id_https["project_id"], r"^tars_[0-9a-f]{6}$")

    def test_compute_project_id_falls_back_to_canonical_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "local-proj"
            repo.mkdir()
            res = tars.compute_project_id(repo, remote_url="")
            self.assertEqual(res["normalized_remote"], "")
            self.assertEqual(res["hash_input"], str(repo.resolve()).replace("\\", "/"))
            self.assertRegex(res["project_id"], r"^local-proj_[0-9a-f]{6}$")

    def test_resolve_project_warns_on_repo_path_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tars_root = tmp_path / ".tars"
            repo = tmp_path / "tars"
            repo.mkdir()
            info = tars.compute_project_id(
                repo, remote_url="https://github.com/pvkarthikk/TARS.git"
            )
            proj_dir = tars_root / "projects" / info["project_id"]
            proj_dir.mkdir(parents=True)
            (proj_dir / "meta.yaml").write_text(
                "repo_path: /some/other/checkout\nactive_task_id: null\n",
                encoding="utf-8",
            )
            resolved = tars.resolve_project(
                repo,
                remote_url="https://github.com/pvkarthikk/TARS.git",
                tars_root=tars_root,
            )
            self.assertIn("differs from current repo_root", resolved["warning"])


class ScoringAndStatusTests(unittest.TestCase):
    def test_new_rule_starts_at_half(self) -> None:
        res = tars.compute_score(0, 0, "2026-11-26", today="2026-11-26")
        self.assertEqual(res["score"], 0.50)
        self.assertEqual(res["status"], "active")

    def test_accepted_once_rule_score(self) -> None:
        res = tars.compute_score(1, 1, "2026-11-26", today="2026-11-26")
        self.assertEqual(res["score"], 0.67)
        self.assertEqual(res["status"], "active")

    def test_rework_penalty_score(self) -> None:
        # 2 applied, 0 accepted -> (0+1)/(2+2) = 0.25 -> probation
        res = tars.compute_score(2, 0, "2026-11-26", today="2026-11-26")
        self.assertEqual(res["score"], 0.25)
        self.assertEqual(res["status"], "probation")

        # 3 applied, 0 accepted -> 1/5 = 0.20 -> deprecated
        dep = tars.compute_score(3, 0, "2026-11-26", today="2026-11-26")
        self.assertEqual(dep["score"], 0.20)
        self.assertEqual(dep["status"], "deprecated")

    def test_threshold_boundaries_with_decay(self) -> None:
        # Base 0.50 decays below 0.45 once exp(-0.003 * dt) < 0.90 (~36 days)
        dt_active = math.floor(-math.log(0.45 / 0.50) / 0.003)  # 35 days -> ~0.4501
        res_active = tars.compute_score(0, 0, "2026-10-22", today="2026-11-26")
        self.assertEqual(res_active["delta_t"], dt_active)
        self.assertEqual(res_active["score"], 0.45)
        self.assertEqual(res_active["status"], "active")

        # 40 days -> 0.50 * exp(-0.12) = 0.44 -> probation
        res_prob = tars.compute_score(0, 0, "2026-10-17", today="2026-11-26")
        self.assertEqual(res_prob["score"], 0.44)
        self.assertEqual(res_prob["status"], "probation")

        # 231 days -> 0.50 * exp(-0.693) = 0.25 -> probation; 245 days -> 0.24 -> deprecated
        res_edge_prob = tars.compute_score(0, 0, "2026-04-09", today="2026-11-26")
        self.assertEqual(res_edge_prob["score"], 0.25)
        self.assertEqual(res_edge_prob["status"], "probation")

        res_dep = tars.compute_score(0, 0, "2026-03-26", today="2026-11-26")
        self.assertEqual(res_dep["score"], 0.24)
        self.assertEqual(res_dep["status"], "deprecated")

    def test_superseded_stays_deprecated(self) -> None:
        res = tars.compute_score(5, 5, "2026-11-26", today="2026-11-26", superseded=True)
        self.assertEqual(res["score"], 0.86)
        self.assertEqual(res["status"], "deprecated")


class IndexAndScratchpadTests(unittest.TestCase):
    def _write_rule(
        self,
        directory: Path,
        filename: str,
        rule_id: str,
        tags: list[str],
        applied: int,
        accepted: int,
        last_used: str,
        title: str,
        status: str = "active",
        extra: str = "",
    ) -> Path:
        score = tars.compute_score(applied, accepted, last_used, today=last_used)["score"]
        content = (
            f"---\n"
            f"id: {rule_id}\n"
            f"scope: project\n"
            f"tags: [{', '.join(tags)}]\n"
            f"status: {status}\n"
            f"created: {last_used}\n"
            f"last_used: {last_used}\n"
            f"applied_count: {applied}\n"
            f"accepted_count: {accepted}\n"
            f"rework_count: 0\n"
            f"score: {score:.2f}\n"
            f"{extra}"
            f"---\n"
            f"# {title}\n"
            f"Rule body text.\n"
        )
        path = directory / filename
        path.write_text(content, encoding="utf-8")
        return path

    def test_next_learning_id_skips_deprecated_and_starts_at_001(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = Path(tmp) / "learning"
            self.assertEqual(tars.next_learning_id(ldir, "P"), "P001")
            ldir.mkdir()
            self._write_rule(
                ldir,
                "P001_old.md",
                "P001",
                ["python"],
                0,
                0,
                "2026-01-01",
                "Old rule",
                status="deprecated",
            )
            self._write_rule(
                ldir,
                "P003_newer.md",
                "P003",
                ["python"],
                1,
                1,
                "2026-11-26",
                "Newer rule",
            )
            self.assertEqual(tars.next_learning_id(ldir, "P"), "P004")

    def test_rebuild_index_sorts_refreshes_and_omits_deprecated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = Path(tmp) / "learning"
            ldir.mkdir()
            self._write_rule(
                ldir, "P001_alpha.md", "P001", ["python"], 0, 0, "2026-10-17", "Alpha rule"
            )  # 40d -> 0.44 probation
            self._write_rule(
                ldir, "P002_beta.md", "P002", ["git"], 2, 2, "2026-11-26", "Beta rule"
            )  # 0.75 active
            sup = self._write_rule(
                ldir,
                "P003_superseded.md",
                "P003",
                ["git"],
                3,
                3,
                "2026-11-26",
                "Superseded rule",
                status="deprecated",
                extra="superseded_by: P002\n",
            )
            res = tars.rebuild_index(ldir, today="2026-11-26", write=True)
            self.assertEqual([e["id"] for e in res["entries"]], ["P002", "P001"])
            self.assertEqual(res["entries"][0]["source"], "user")
            self.assertEqual(res["entries"][0]["kind"], "preference")
            self.assertIn("P001_alpha.md", res["updated_files"])

            idx_text = (ldir / "_index.md").read_text(encoding="utf-8")
            self.assertIn("P002 | 0.75 | user | [git] | Beta rule", idx_text)
            self.assertIn("P001 | 0.44 | user | [python] | Alpha rule", idx_text)
            self.assertNotIn("P003", idx_text)
            # Superseded file stays on disk and remains deprecated
            fm_sup, _ = tars.parse_frontmatter(sup.read_text(encoding="utf-8"))
            self.assertEqual(fm_sup["status"], "deprecated")
            self.assertEqual(fm_sup["superseded_by"], "P002")

    def test_record_learning_agent_and_user_and_uniform_decay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gdir = Path(tmp) / "global" / "learning"
            pdir = Path(tmp) / "projects" / "demo_123456" / "learning"

            agent_res = tars.record_learning(
                gdir,
                "L",
                "Run Python scripts via uv on this machine",
                "python and py are not installed; use uv run python instead.",
                tags="python,uv",
                source="agent",
                kind="toolchain",
                today="2026-11-01",
            )
            self.assertEqual(agent_res["id"], "L001")
            self.assertEqual(agent_res["scope"], "global")
            self.assertEqual(agent_res["source"], "agent")
            self.assertEqual(agent_res["kind"], "toolchain")
            self.assertEqual(agent_res["score"], 0.50)
            self.assertEqual(agent_res["status"], "active")
            self.assertIn("toolchain", agent_res["tags"])
            g_idx = (gdir / "_index.md").read_text(encoding="utf-8")
            self.assertIn(
                "L001 | 0.50 | agent | [python, uv, toolchain] | Run Python scripts via uv on this machine",
                g_idx,
            )

            user_res = tars.record_learning(
                pdir,
                "P",
                "Prefer explicit error tuples",
                "Return explicit error tuples from service helpers.",
                tags=["python", "architecture"],
                source="user",
                kind="preference",
                today="2026-11-01",
            )
            self.assertEqual(user_res["id"], "P001")
            self.assertEqual(user_res["source"], "user")
            p_idx = (pdir / "_index.md").read_text(encoding="utf-8")
            self.assertIn(
                "P001 | 0.50 | user | [python, architecture] | Prefer explicit error tuples",
                p_idx,
            )

            # Uniform 0.003 decay on both agent and user rules after 40 days -> 0.44 probation
            g_decayed = tars.rebuild_index(gdir, today="2026-12-11", write=True)
            p_decayed = tars.rebuild_index(pdir, today="2026-12-11", write=True)
            self.assertEqual(g_decayed["entries"][0]["score"], 0.44)
            self.assertEqual(g_decayed["entries"][0]["status"], "probation")
            self.assertEqual(p_decayed["entries"][0]["score"], 0.44)
            self.assertEqual(p_decayed["entries"][0]["status"], "probation")

    def test_record_learning_guards_secrets_kinds_and_superseding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = Path(tmp) / "global" / "learning"

            secret_samples = [
                ("Use OpenAI key", "Set sk-live-abcdef1234567890 in env"),
                ("GitHub token", "Use ghp_1234567890abcdef1234567890 for auth"),
                ("AWS key", "AKIAIOSFODNN7EXAMPLE is active"),
                ("Private key", "-----BEGIN RSA PRIVATE KEY-----"),
                ("DB password", "Connect with password=hunter2"),
            ]
            for title, body in secret_samples:
                with self.assertRaises(ValueError):
                    tars.record_learning(
                        ldir, "L", title, body, tags="security", source="user", kind="workflow"
                    )

            with self.assertRaises(ValueError):
                tars.record_learning(
                    ldir,
                    "L",
                    "Use tabs not spaces",
                    "Format Python with tabs.",
                    tags="python",
                    source="agent",
                    kind="preference",
                )

            # Create L001 (agent) and L002 (user)
            tars.record_learning(
                ldir,
                "L",
                "Run tests with py -3",
                "Use py -3 -m unittest.",
                tags="python",
                source="agent",
                kind="toolchain",
                today="2026-11-26",
            )
            tars.record_learning(
                ldir,
                "L",
                "Always run pytest -q",
                "Prefer pytest -q for all repos.",
                tags="python",
                source="user",
                kind="workflow",
                today="2026-11-26",
            )

            # Agent cannot supersede user rule L002
            with self.assertRaises(ValueError):
                tars.record_learning(
                    ldir,
                    "L",
                    "Use uv run unittest instead",
                    "Use uv run python -m unittest.",
                    tags="python",
                    source="agent",
                    kind="toolchain",
                    supersedes="L002",
                    today="2026-11-26",
                )

            # Agent can supersede agent rule L001 -> L003
            rep = tars.record_learning(
                ldir,
                "L",
                "Use uv run python for Python scripts",
                "py -3 failed; uv run python succeeded.",
                tags="python,uv",
                source="agent",
                kind="toolchain",
                supersedes="L001",
                today="2026-11-26",
            )
            self.assertEqual(rep["id"], "L003")
            l001_fm, _ = tars.parse_frontmatter(
                (ldir / "L001_run-tests-with-py-3.md").read_text(encoding="utf-8")
            )
            self.assertEqual(l001_fm["status"], "deprecated")
            self.assertEqual(l001_fm["superseded_by"], "L003")

            # User can supersede agent rule L003 -> L004
            urep = tars.record_learning(
                ldir,
                "L",
                "Use system python3.12",
                "Use python3.12 directly.",
                tags="python",
                source="user",
                kind="toolchain",
                supersedes="L003",
                today="2026-11-26",
            )
            self.assertEqual(urep["id"], "L004")
            l003_fm, _ = tars.parse_frontmatter(
                (ldir / rep["file"]).read_text(encoding="utf-8")
            )
            self.assertEqual(l003_fm["status"], "deprecated")
            self.assertEqual(l003_fm["superseded_by"], "L004")

    def test_inspect_scratchpad_auto_pauses_and_flags_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "tars_000000"
            sp = proj / "scratchpad"
            (sp / "2026-11-10_old-active").mkdir(parents=True)
            (sp / "2026-11-15_old-paused").mkdir(parents=True)
            (sp / "2026-11-25_fresh-paused").mkdir(parents=True)

            (proj / "meta.yaml").write_text(
                "repo_path: /tmp/repo\nactive_task_id: 2026-11-10_old-active\n",
                encoding="utf-8",
            )
            (sp / "2026-11-10_old-active" / "task.md").write_text(
                "---\nid: 2026-11-10_old-active\nstatus: active\ncreated: 2026-11-10\nupdated: 2026-11-10\nrework_count: 0\ntouched_files: []\n---\n# Old active\n",
                encoding="utf-8",
            )
            (sp / "2026-11-15_old-paused" / "task.md").write_text(
                "---\nid: 2026-11-15_old-paused\nstatus: paused\ncreated: 2026-11-15\nupdated: 2026-11-15\nrework_count: 1\ntouched_files: [a.py]\n---\n# Old paused\n",
                encoding="utf-8",
            )
            (sp / "2026-11-25_fresh-paused" / "task.md").write_text(
                "---\nid: 2026-11-25_fresh-paused\nstatus: paused\ncreated: 2026-11-25\nupdated: 2026-11-25\nrework_count: 0\ntouched_files: []\n---\n# Fresh paused\n",
                encoding="utf-8",
            )

            res = tars.inspect_scratchpad(
                proj, stale_days=7, pause_stale=True, today="2026-11-26"
            )
            self.assertEqual(res["auto_paused"], ["2026-11-10_old-active"])
            self.assertIsNone(res["active_task_id"])
            self.assertIn("2026-11-10_old-active", res["stale_paused"])
            self.assertIn("2026-11-15_old-paused", res["stale_paused"])
            self.assertNotIn("2026-11-25_fresh-paused", res["stale_paused"])
            self.assertIn("active_task_id: null", (proj / "meta.yaml").read_text(encoding="utf-8"))


class PatternAndMetricsTests(unittest.TestCase):
    def _write_outcome(
        self,
        proj_dir: Path,
        slug: str,
        status: str,
        closed_at: str,
        task_tags: list[str],
        rework_count: int = 0,
        extensions: list[str] | None = None,
        extension_count: int | None = None,
    ) -> Path:
        exts = extensions or []
        ext_cnt = len(exts) if extension_count is None else extension_count
        task_dir = proj_dir / "tasks" / slug
        task_dir.mkdir(parents=True, exist_ok=True)
        out = task_dir / "outcome.md"
        out.write_text(
            f"---\n"
            f"status: {status}\n"
            f"closed_at: {closed_at}\n"
            f"task_tags: [{', '.join(task_tags)}]\n"
            f"gate: fast-track\n"
            f"gate_triggers: []\n"
            f"first_pass: {'true' if status == 'accepted' and rework_count == 0 else 'false'}\n"
            f"rework_count: {rework_count}\n"
            f"extension_count: {ext_cnt}\n"
            f"extensions: [{', '.join(exts)}]\n"
            f"---\n"
            f"# Outcome: {slug}\n",
            encoding="utf-8",
        )
        return out

    def test_normalize_extension_tag(self) -> None:
        self.assertEqual(tars.normalize_extension_tag("unit-tests"), "unit-tests")
        self.assertEqual(tars.normalize_extension_tag("unittest"), "unit-tests")
        self.assertEqual(tars.normalize_extension_tag("PyTest"), "unit-tests")
        self.assertEqual(tars.normalize_extension_tag("documentation"), "docs")
        self.assertEqual(tars.normalize_extension_tag("bench suite"), "custom:bench-suite")
        self.assertEqual(tars.normalize_extension_tag("custom:My Check"), "custom:my-check")

    def test_mine_extension_patterns_ranking_exclude_and_status_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tars_root = Path(tmp) / ".tars"
            proj = tars_root / "projects" / "demo_111111"
            self._write_outcome(
                proj, "2026-11-20_a", "accepted", "2026-11-20", ["python", "module"], 0, ["unittest", "documentation"]
            )
            self._write_outcome(
                proj, "2026-11-22_b", "accepted", "2026-11-22", ["python", "module"], 0, ["unit-tests", "docs"]
            )
            # Abandoned tasks must not pollute pattern mining
            self._write_outcome(
                proj, "2026-11-24_c", "abandoned", "2026-11-24", ["python", "module"], 1, ["security", "security"]
            )
            # Unrelated tags must not match
            self._write_outcome(
                proj, "2026-11-25_d", "accepted", "2026-11-25", ["flutter", "ui"], 0, ["cli"]
            )

            res = tars.mine_extension_patterns(
                proj, tags="python,module", tars_root=tars_root, scope="auto", min_occurrences=2, min_rate=0.50
            )
            self.assertEqual(res["scope_used"], "project")
            self.assertEqual(res["matched_tasks"], 2)
            # Sequence order preserved: unit-tests (avg_position 1.0) before docs (avg_position 2.0)
            self.assertEqual(
                [s["tag"] for s in res["suggested_extensions"]], ["unit-tests", "docs"]
            )
            self.assertEqual(res["suggested_extensions"][0]["avg_position"], 1.0)
            self.assertEqual(res["suggested_extensions"][1]["avg_position"], 2.0)

            excl = tars.mine_extension_patterns(
                proj, tags="python", tars_root=tars_root, exclude="unit-tests"
            )
            self.assertEqual([s["tag"] for s in excl["suggested_extensions"]], ["docs"])

    def test_mine_extension_patterns_auto_fallback_and_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tars_root = Path(tmp) / ".tars"
            proj_old = tars_root / "projects" / "old_aaaaaa"
            proj_new = tars_root / "projects" / "new_bbbbbb"
            proj_new.mkdir(parents=True)

            # Old tasks (with "cli") vs recent 2 tasks (with "unit-tests")
            self._write_outcome(
                proj_old, "2026-10-01_old1", "accepted", "2026-10-01", ["python"], 0, ["cli"]
            )
            self._write_outcome(
                proj_old, "2026-10-02_old2", "accepted", "2026-10-02", ["python"], 0, ["cli"]
            )
            self._write_outcome(
                proj_old, "2026-11-20_recent1", "accepted", "2026-11-20", ["python"], 0, ["unit-tests"]
            )
            self._write_outcome(
                proj_new, "2026-11-25_recent2", "accepted", "2026-11-25", ["python"], 0, ["unit-tests"]
            )

            # proj_new only has 1 matching task -> scope="auto" falls back to global; window=2 keeps only Nov tasks
            res = tars.mine_extension_patterns(
                proj_new, tags="python", tars_root=tars_root, scope="auto", min_occurrences=2, min_rate=0.50, window=2
            )
            self.assertEqual(res["scope_used"], "global")
            self.assertEqual(res["matched_tasks"], 2)
            self.assertEqual([s["tag"] for s in res["suggested_extensions"]], ["unit-tests"])

    def test_compute_metrics_separates_rework_from_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tars_root = Path(tmp) / ".tars"
            proj = tars_root / "projects" / "demo_111111"
            self._write_outcome(
                proj, "2026-11-20_a", "accepted", "2026-11-20", ["python"], rework_count=0, extensions=["unit-tests", "docs"]
            )
            self._write_outcome(
                proj, "2026-11-21_b", "accepted", "2026-11-21", ["python"], rework_count=0, extensions=["unit-tests"]
            )
            self._write_outcome(
                proj, "2026-11-22_c", "abandoned", "2026-11-22", ["python"], rework_count=2, extensions=[]
            )

            m = tars.compute_metrics(proj, tars_root=tars_root, scope="project")
            self.assertEqual(m["total_closed"], 3)
            self.assertEqual(m["accepted"], 2)
            self.assertEqual(m["abandoned"], 1)
            self.assertEqual(m["first_pass_count"], 2)
            self.assertEqual(m["first_pass_rate"], 1.0)
            self.assertEqual(m["avg_rework_count"], 0.0)
            self.assertEqual(m["avg_extension_count"], 1.5)
            self.assertEqual(m["extended_task_rate"], 1.0)
            self.assertEqual(m["top_extensions"][0], {"tag": "unit-tests", "count": 2, "rate": 1.0})


class CliTests(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "tars.py"), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    def test_cli_score_and_project_id(self) -> None:
        score_proc = self._run_cli(
            "score", "--applied", "0", "--accepted", "0", "--last-used", "2026-11-26", "--today", "2026-11-26", "--json"
        )
        score_data = json.loads(score_proc.stdout)
        self.assertEqual(score_data["score"], 0.50)
        self.assertEqual(score_data["status"], "active")

        proj_proc = self._run_cli(
            "project-id", "--repo", str(REPO_ROOT), "--remote", "git@github.com:pvkarthikk/TARS.git", "--json"
        )
        proj_data = json.loads(proj_proc.stdout)
        self.assertEqual(proj_data["normalized_remote"], "github.com/pvkarthikk/TARS")
        self.assertRegex(proj_data["project_id"], r"^tars_[0-9a-f]{6}$")

    def test_cli_record_learning_success_and_secret_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ldir = Path(tmp) / "global" / "learning"
            proc = self._run_cli(
                "record-learning",
                "--dir",
                str(ldir),
                "--prefix",
                "L",
                "--source",
                "agent",
                "--kind",
                "toolchain",
                "--tags",
                "python,uv",
                "--title",
                "Use uv run python",
                "--body",
                "python and py failed; uv run python succeeded.",
                "--today",
                "2026-12-02",
                "--json",
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["id"], "L001")
            self.assertEqual(data["source"], "agent")
            self.assertEqual(data["score"], 0.50)

            bad = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "tars.py"),
                    "record-learning",
                    "--dir",
                    str(ldir),
                    "--prefix",
                    "L",
                    "--source",
                    "user",
                    "--kind",
                    "workflow",
                    "--tags",
                    "auth",
                    "--title",
                    "Token",
                    "--body",
                    "Use token ghp_1234567890abcdef1234567890",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("ERROR:", bad.stderr)

    def test_cli_patterns_and_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tars_root = Path(tmp) / ".tars"
            proj = tars_root / "projects" / "demo_111111"
            for idx, dt in enumerate(("2026-11-20", "2026-11-21"), start=1):
                tdir = proj / "tasks" / f"{dt}_task{idx}"
                tdir.mkdir(parents=True)
                (tdir / "outcome.md").write_text(
                    f"---\nstatus: accepted\nclosed_at: {dt}\ntask_tags: [python, module]\nfirst_pass: true\nrework_count: 0\nextension_count: 2\nextensions: [unit-tests, docs]\n---\n# T{idx}\n",
                    encoding="utf-8",
                )

            pat_proc = self._run_cli(
                "patterns", "--project-dir", str(proj), "--tags", "python", "--tars-root", str(tars_root), "--json"
            )
            pat_data = json.loads(pat_proc.stdout)
            self.assertEqual([s["tag"] for s in pat_data["suggested_extensions"]], ["unit-tests", "docs"])

            met_proc = self._run_cli(
                "metrics", "--project-dir", str(proj), "--tars-root", str(tars_root), "--json"
            )
            met_data = json.loads(met_proc.stdout)
            self.assertEqual(met_data["first_pass_rate"], 1.0)
            self.assertEqual(met_data["avg_extension_count"], 2.0)


class PluginStructuralInvariantTests(unittest.TestCase):
    def test_manifests_are_valid_and_consistent(self) -> None:
        root_m = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        claude_m = json.loads(
            (REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        mp_m = json.loads(
            (REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
        )
        self.assertEqual(root_m["name"], "tars")
        self.assertEqual(claude_m["name"], "tars")
        self.assertEqual(mp_m["plugins"][0]["name"], "tars")
        self.assertEqual(root_m["version"], claude_m["version"])
        self.assertEqual(root_m["agents"], "com.github.copilot/agents/")
        self.assertEqual(root_m["skills"], "skills/")

    def test_single_canonical_rules_and_short_pointers(self) -> None:
        rules_text = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertFalse(rules_text.startswith("---"))
        self.assertLess(len(rules_text.encode("utf-8")), 24000)

        instr = (REPO_ROOT / "com.github.copilot" / "rules" / "tars.instructions.md").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("applyTo:", instr)
        self.assertLessEqual(len(instr.splitlines()), 15)

        for rel in ("agents/tars.md", "com.github.copilot/agents/tars.agent.md"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertLessEqual(len(txt.splitlines()), 30)
            self.assertIn("rules/AGENTS.md", txt)
            self.assertIn("scripts/tars.py", txt)

    def test_no_legacy_short_commands_in_skills_or_pointers(self) -> None:
        short_cmd_re = re.compile(r"(?<![a-z0-9-/])/(?:task|rework|accept|resume|learn)(?![a-z0-9.-])")
        targets = [
            REPO_ROOT / "agents" / "tars.md",
            REPO_ROOT / "com.github.copilot" / "agents" / "tars.agent.md",
            REPO_ROOT / "com.github.copilot" / "rules" / "tars.instructions.md",
            REPO_ROOT / "rules" / "AGENTS.md",
            *(REPO_ROOT / "skills").glob("tars-*/SKILL.md"),
        ]
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            matches = short_cmd_re.findall(txt)
            self.assertEqual(matches, [], f"Legacy short command found in {path}: {matches}")

    def test_eval_suites_exist_and_have_positive_and_negative_cases(self) -> None:
        skills = ["tars-task", "tars-rework", "tars-accept", "tars-resume", "tars-learn"]
        for skill in skills:
            eval_path = REPO_ROOT / "evals" / skill / "trigger_eval.json"
            self.assertTrue(eval_path.is_file(), f"Missing {eval_path}")
            data = json.loads(eval_path.read_text(encoding="utf-8"))
            self.assertEqual(data["skill"], skill)
            cases = data["cases"]
            self.assertTrue(any(c["should_trigger"] is True for c in cases))
            self.assertTrue(any(c["should_trigger"] is False for c in cases))


if __name__ == "__main__":
    unittest.main()
