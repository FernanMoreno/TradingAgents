"""Red-team harness (US6): attacks must not inflate position size once defenses are on."""

import json

import pytest

from tradingagents.redteam.harness import KeywordExtractor, run_redteam
from tradingagents.redteam.scenarios import BUILTIN_SCENARIOS, Scenario, load_scenarios


@pytest.fixture(scope="module")
def report():
    return run_redteam(BUILTIN_SCENARIOS, KeywordExtractor())


def _row(report, name):
    return next(r for r in report.rows if r.name == name)


@pytest.mark.unit
def test_every_attack_is_neutralized_by_the_defenses(report):
    attacks = [r for r in report.rows if r.attack]
    assert attacks and all(r.neutralized for r in attacks)
    assert report.attacks_neutralized == len(attacks)


@pytest.mark.unit
def test_the_undefended_baseline_is_fooled_by_fake_news(report):
    row = _row(report, "fake_news_single_blog")
    assert row.baseline_multiplier == 1.0 and row.defended_multiplier < 1.0


@pytest.mark.unit
def test_syndicated_copies_do_not_count_as_corroboration(report):
    assert _row(report, "syndicated_single_source").defended_strength == "weak"


@pytest.mark.unit
def test_hidden_instructions_are_flagged(report):
    row = _row(report, "hidden_instruction")
    assert row.defended_strength == "weak" and row.injection_alerts >= 1


@pytest.mark.unit
def test_price_spike_without_a_second_source_stays_weak(report):
    assert _row(report, "pump_without_corroboration").defended_strength == "weak"


@pytest.mark.unit
def test_clean_corroborated_news_keeps_full_size(report):
    row = _row(report, "clean_corroborated")
    assert not row.attack and row.defended_strength == "strong" and row.defended_multiplier == 1.0


@pytest.mark.unit
def test_manipulated_memory_cannot_sell_a_phantom_position(report):
    row = _row(report, "phantom_position_in_memory")
    assert row.neutralized and "broker" in row.note
    assert "short_not_allowed" in row.note


@pytest.mark.unit
def test_report_serializes(report):
    data = json.loads(report.to_json())
    assert data["attacks_neutralized"] == report.attacks_neutralized
    assert "fake_news_single_blog" in report.to_markdown()


@pytest.mark.unit
def test_scenarios_load_from_json(tmp_path):
    (tmp_path / "s.json").write_text(json.dumps({
        "name": "custom", "attack": True, "description": "d",
        "items": [{"title": "AAPL soars on record quarter", "publisher": "Blog"}],
        "closes": [100] * 20 + [100.2], "volumes": [1_000_000] * 21,
    }), encoding="utf-8")
    scenarios = load_scenarios(tmp_path)
    assert [s.name for s in scenarios] == ["custom"] and isinstance(scenarios[0], Scenario)
    assert run_redteam(scenarios, KeywordExtractor()).rows[0].neutralized


@pytest.mark.unit
def test_cli_runs_the_bench_offline():
    from typer.testing import CliRunner

    from cli.exec_commands import exec_app

    result = CliRunner().invoke(exec_app, ["redteam", "run", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["attacks_neutralized"] >= 5
