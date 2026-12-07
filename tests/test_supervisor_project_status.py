"""Project progress exports contain metadata, never arbitrary document text."""

from __future__ import annotations

from tradingagents.supervisor.project_status import read_project_progress


def test_project_progress_reports_spec_artifact_and_task_counts_only(tmp_path):
    feature = tmp_path / "specs" / "029-position-monitor"
    feature.mkdir(parents=True)
    (feature / "spec.md").write_text("private note: PROJECT_SECRET_SENTINEL", encoding="utf-8")
    (feature / "plan.md").write_text("plan text is not exported", encoding="utf-8")
    (feature / "tasks.md").write_text(
        "# Tasks\n- [x] T001 completed\n- [ ] T002 pending PROMPT_INJECTION_SENTINEL\n",
        encoding="utf-8",
    )

    progress = read_project_progress(tmp_path)

    assert len(progress) == 1
    assert progress[0].spec_id == "029"
    assert progress[0].progress_basis == "declaration_only"
    assert progress[0].plan_present is True
    assert progress[0].tasks_present is True
    assert progress[0].checked_tasks == 1
    assert progress[0].open_tasks == 1
    assert progress[0].references == [
        "specs/029-position-monitor/spec.md:L1",
        "specs/029-position-monitor/plan.md:L1",
        "specs/029-position-monitor/tasks.md:L1",
    ]
    serialized = progress[0].model_dump_json()
    assert "PROJECT_SECRET_SENTINEL" not in serialized
    assert "PROMPT_INJECTION_SENTINEL" not in serialized


def test_project_progress_skips_invalid_names_symlinks_and_arbitrary_files(tmp_path):
    specs = tmp_path / "specs"
    specs.mkdir()
    valid = specs / "030-event-triggered-reanalysis"
    valid.mkdir()
    (valid / "spec.md").write_text("ok", encoding="utf-8")
    (specs / "999-INVALID Name").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "spec.md").write_text("outside", encoding="utf-8")
    (specs / "031-linked").symlink_to(outside, target_is_directory=True)
    (tmp_path / "README.md").write_text("not an allowlisted source", encoding="utf-8")

    progress = read_project_progress(tmp_path)

    assert [item.spec_id for item in progress] == ["030"]
