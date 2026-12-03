"""Output resilience: stdout failures must not abort the gate run.

Background: eight nightly QG1 batch runs (2026-11-20 → 2026-12-03,
CC-149) crashed in print_summary() with ``BlockingIOError: [Errno 11]
write could not complete without blocking`` — the job's stdout was left
O_NONBLOCK by an earlier subprocess in the CI job, and the ~250 KB
summary burst outran the runner's log drain. The crash landed after
evaluation but before write_artifacts() and the Jira gate writes, so
each failed night silently lost the whole label sync.

These tests pin the two guards: blocking stdio is restored at startup,
and a summary-print failure no longer precedes the artifact write and
the gate label/comment writes.
"""
import fcntl
import io
import os
from unittest.mock import patch

import scripts.quality_gate as qg


def _write_config(tmp_path):
    """Minimal pipeline-settings.yaml with no hard checks."""
    settings = {
        "jql": {
            "scopes": [
                {"project": "RHAISTRAT", "issuetypes": ["Feature"]},
            ],
            "excluded_statuses": ["Closed", "Resolved", "Cancelled"],
            "skip_labels": [],
            "target_versions": ["3.9 EA1 RHOAI RELEASE"],
        },
        "labels": {
            "gate_pass": "rp-qg1-pass",
            "gate_fail": "rp-qg1-fail",
            "auto_rice": "rp-qg1-auto-rice",
        },
        "checks": {"hard_checks": []},
    }
    cfg = tmp_path / "pipeline-settings.yaml"
    cfg.write_text(
        __import__("yaml").safe_dump(settings), encoding="utf-8"
    )
    return str(cfg)


class TestRestoreBlockingStdio:
    def test_clears_nonblocking_flag(self, monkeypatch):
        read_fd, write_fd = os.pipe()
        os.set_blocking(write_fd, False)
        stream = os.fdopen(write_fd, "w")
        monkeypatch.setattr(qg.sys, "stdout", stream)
        monkeypatch.setattr(qg.sys, "stderr", stream)
        try:
            qg._restore_blocking_stdio()
            flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
            assert flags & os.O_NONBLOCK == 0
        finally:
            os.close(read_fd)
            stream.close()

    def test_tolerates_replaced_streams(self, monkeypatch):
        # Streams without a real fileno (test capture, redirections) must
        # not crash startup.
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())
        monkeypatch.setattr(qg.sys, "stderr", io.StringIO())
        qg._restore_blocking_stdio()  # must not raise


class TestSummaryPrintDoesNotAbortRun:
    def test_writes_survive_summary_print_crash(
        self, monkeypatch, tmp_path, capsys
    ):
        """A BlockingIOError mid-summary must not kill artifacts or writes.

        Regression test for the CC-149 crash: print_summary() ran before
        write_artifacts() and the Jira write loop, so an EAGAIN on stdout
        lost the whole night's label sync.
        """
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}

        with patch.object(qg, "verify_credentials"), patch.object(
            qg, "discover_issues", return_value=[issue]
        ), patch.object(qg, "enrich_issues_with_child_epics"), patch.object(
            qg,
            "print_summary",
            side_effect=BlockingIOError(
                11, "write could not complete without blocking"
            ),
        ), patch.object(
            qg,
            "write_artifacts",
            return_value=str(tmp_path / "artifacts" / "run-data.json"),
        ) as mock_write_artifacts, patch.object(
            qg, "write_issue_gate_result"
        ) as mock_write_gate:
            qg.main(["--config", cfg])

        assert mock_write_artifacts.called
        assert mock_write_gate.called
        err = capsys.readouterr().err
        assert "summary output failed" in err

    def test_artifacts_written_before_summary_print(
        self, monkeypatch, tmp_path
    ):
        """Ordering guard: run-data.json is on disk before the big print."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}
        order = []

        def fake_write_artifacts(_run_data):
            order.append("artifacts")
            return str(tmp_path / "artifacts" / "run-data.json")

        def fake_print_summary(_results):
            order.append("summary")

        with patch.object(qg, "verify_credentials"), patch.object(
            qg, "discover_issues", return_value=[issue]
        ), patch.object(qg, "enrich_issues_with_child_epics"), patch.object(
            qg, "write_artifacts", side_effect=fake_write_artifacts
        ), patch.object(
            qg, "print_summary", side_effect=fake_print_summary
        ), patch.object(qg, "write_issue_gate_result"):
            qg.main(["--config", cfg])

        assert order == ["artifacts", "summary"]
