from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pandas as pd
import duckdb
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest

from whereabouts.evaluation import streamlit_app as app
from whereabouts.evaluation.dataset import (
    AcceptableMatch,
    EvaluationCase,
    ReviewStore,
    file_hash,
    write_json,
)
from whereabouts.evaluation.engine import RunConfig, run_filename, score_case


def example_run() -> dict:
    cases = [
        EvaluationCase(str(index), address, [AcceptableMatch(address="CORRECT")])
        for index, address in enumerate(["FIRST", "DUPLICATE", "DUPLICATE"])
    ]
    return {
        "schema_version": 1,
        "run_id": "a" * 32,
        "experiment": "Baseline",
        "config": asdict(RunConfig("test")),
        "timing": {
            "measured_seconds": 1.25,
            "setup_seconds": 0.1,
            "warmup_seconds": 0.2,
            "wall_seconds": 2,
        },
        "rows": [
            score_case(
                cases[0],
                [{"address": "correct", "score": 0.9, "reference_id": "1"}],
                0.5,
            ),
            score_case(
                cases[1], [{"address": "WRONG", "score": 0.9, "reference_id": "2"}], 0.5
            ),
            score_case(cases[2], [], 0.5),
        ],
    }


def test_annotations_are_run_specific_and_clearable(tmp_path: Path) -> None:
    run = example_run()
    store = app.ErrorAnnotations(tmp_path / "errors.sqlite3")
    store.save(run["run_id"], "1", " Wrong house number ")
    store.save("other run", "1", "Different error")
    assert app.error_counts(run, store.latest(run["run_id"])) == {
        "Wrong house number": 1,
        "Unclassified": 1,
    }
    store.save(run["run_id"], "1", "")
    assert app.error_counts(run, store.latest(run["run_id"])) == {"Unclassified": 2}
    store.save("other run", "2", "Different error")
    assert store.error_types() == ["Different error", "Wrong house number"]
    frame = app.result_frame(run)
    assert list(frame.columns) == [
        "input_address",
        "matched_address",
        "matched_similarity",
        "correct_address",
        "correct_similarity",
    ]
    assert frame.iloc[2]["matched_address"] == ""
    assert (
        frame.iloc[0]["matched_similarity"]
        == frame.iloc[0]["correct_similarity"]
        == 0.9
    )
    assert pd.isna(frame.iloc[1]["correct_similarity"])
    assert pd.isna(frame.iloc[2]["matched_similarity"])


def test_streamlit_loads_results_metrics_error_breakdown_and_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "RUNS", tmp_path)
    run = example_run()
    path = tmp_path / f"{run['run_id']}.json"
    write_json(path, run)
    app.ErrorAnnotations(tmp_path / "errors.sqlite3").save(
        run["run_id"], "1", "Wrong number"
    )
    app.ErrorAnnotations(tmp_path / "errors.sqlite3").save(
        "other run", "old-case", "Wrong street"
    )
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    )
    test.session_state["active_run"] = str(path)
    test.run()
    assert not test.exception
    assert [tab.label for tab in test.tabs] == [
        "Match addresses",
        "Error breakdown",
        "Compare saved runs",
        "Reference lookup",
    ]
    assert {metric.label: metric.value for metric in test.metric} == {
        "Total addresses": "3",
        "Correctly matched": "1 (33.3%)",
        "Unmatched / incorrect": "2 (66.7%)",
        "Error types": "1",
        "Geocoding time": "1.250 s",
    }
    pd.testing.assert_frame_equal(test.dataframe[0].value, app.result_frame(run))
    assert "#d4edda" in test.dataframe[0].proto.arrow_data.styler.styles
    assert "#f8d7da" in test.dataframe[0].proto.arrow_data.styler.styles
    assert set(test.dataframe[1].value["error_type"]) == {
        "Wrong number",
        "Unclassified",
    }
    test.session_state[f"results-{run['run_id']}"] = {
        "selection": {"rows": [1], "columns": []}
    }
    test.run()
    assert not test.exception
    field = next(element for element in test.selectbox if element.label == "Error type")
    assert field.options == [
        "Unclassified (clear error type)",
        "Wrong number",
        "Wrong street",
    ]
    field.set_value("Wrong street")
    next(button for button in test.button if button.label == "Save error type").click()
    test.run()
    assert not test.exception
    assert (
        app.ErrorAnnotations(tmp_path / "errors.sqlite3").latest(run["run_id"])["1"]
        == "Wrong street"
    )
    store = app.ErrorAnnotations(tmp_path / "errors.sqlite3")
    next(field for field in test.selectbox if field.label == "Error type").set_value("")
    next(button for button in test.button if button.label == "Save error type").click()
    test.run()
    assert not test.exception
    assert store.latest(run["run_id"])["1"] == ""
    assert "Wrong street" in store.error_types()


def test_saved_run_selector_loads_timestamped_and_legacy_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "RUNS", tmp_path)
    legacy = example_run()
    write_json(tmp_path / f"{legacy['run_id']}.json", legacy)
    recent = {
        **example_run(),
        "run_id": "b" * 32,
        "started_at": "2026-11-29T14:10:26.123456+11:00",
    }
    path = tmp_path / run_filename(recent)
    write_json(path, recent)
    write_json(tmp_path / "comparison.json", {"not": "a run"})
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    ).run()
    selector = next(
        field for field in test.selectbox if field.label == "Open a saved run"
    )
    assert selector.options == ["Select a saved run", path.stem, legacy["run_id"]]
    selector.set_value(path)
    test.run()
    next(button for button in test.button if button.label == "Load saved run").click()
    test.run()
    assert not test.exception
    assert test.session_state["displayed_run"]["run_id"] == recent["run_id"]


def test_match_button_imports_csv_runs_selected_configuration_and_saves_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "example_data").mkdir()
    (tmp_path / "whereabouts/models").mkdir(parents=True)
    csv = tmp_path / "example_data/test_set_au.csv"
    csv.write_text(
        "input_address,best_match\nFIRST,CORRECT\nDUPLICATE,CORRECT\nDUPLICATE,CORRECT\n"
    )
    (tmp_path / "whereabouts/models/reference.db").write_bytes(b"snapshot")
    nested = tmp_path / "whereabouts/models/snapshots"
    nested.mkdir()
    alternate = nested / "reference.db"
    alternate.write_bytes(b"alternate")
    runs = tmp_path / "runs"
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "RUNS", runs)
    calls = []

    def match(
        root: Path,
        output: Path,
        dataset: Path,
        config: RunConfig,
        experiment: str,
        version: object,
    ) -> Path:
        from whereabouts.evaluation.dataset import EvaluationDataset

        imported = EvaluationDataset.load(dataset)
        assert [case.input_address for case in imported.cases] == [
            "FIRST",
            "DUPLICATE",
            "DUPLICATE",
        ]
        assert len({case.case_id for case in imported.cases}) == 3
        calls.append((config, experiment, version))
        path = output / ("a" * 32 + ".json")
        run = example_run()
        run["database"] = {"path": str(alternate), "sha256": file_hash(alternate)}
        write_json(path, run)
        return path

    monkeypatch.setattr(app, "run_version", match)
    monkeypatch.setattr(app, "add_pair_similarities", lambda run, reference: run)
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    ).run()
    approved = app.approved_reference_databases()
    selected_id = next(key for key, path in approved.items() if path == alternate)
    selector = next(
        field
        for field in test.selectbox
        if field.label == "Reference database snapshot"
    )
    assert selector.options == ["reference.db", "snapshots/reference.db"]
    selector.set_value(selected_id)
    assert (
        next(
            field
            for field in test.selectbox
            if field.label == "Lookup reference database"
        ).options
        == selector.options
    )
    assert not any(
        "database path" in field.label.lower() or ".db path" in field.label
        for field in test.text_input
    )
    next(button for button in test.button if button.label == "Match addresses").click()
    test.run()
    assert not test.exception
    assert not test.error
    assert calls[0][0].reference_path == str(alternate)
    assert calls[0][1:] == ("Baseline", None)
    assert len(test.metric) == 5

    csv.write_text("wrong_header,best_match\nFIRST,CORRECT\n")
    next(button for button in test.button if button.label == "Match addresses").click()
    test.run()
    assert not test.exception
    assert "input_address and best_match" in test.error[0].value
    assert len(calls) == 1


def test_correct_match_dialog_filters_selects_and_persists_a_label_proposal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "RUNS", tmp_path / "runs")
    models = tmp_path / "whereabouts/models"
    models.mkdir(parents=True)
    reference = models / "reference.db"
    with duckdb.connect(str(reference)) as con:
        con.execute("""
            CREATE TABLE addrtext_with_detail AS
            SELECT * FROM (VALUES
                (1, 'CORRECT', 'CORRECT', 'BRUNSWICK', 'VIC', '3056'),
                (2, 'WRONG', 'WRONG', 'BRUNSWICK', 'VIC', '3056'),
                (3, 'OTHER', '115 SYDNEY RD', 'BRUNSWICK', 'NSW', '3056'),
                (4, 'OTHER', '115 SYDNEY RD', 'BRUNSWICK', 'VIC', '9999')
            ) AS t(addr_id, address_label, addr, suburb, state, postcode)
        """)
    run = example_run()
    run["dataset"] = {"sha256": "dataset-checksum"}
    run["database"] = {"path": str(reference), "sha256": file_hash(reference)}
    run["rows"][1]["case"]["label_status"] = "verified"
    run["rows"][1]["case"]["evidence"] = "Original reference evidence"
    path = app.RUNS / f"{run['run_id']}.json"
    write_json(path, run)
    before = file_hash(path)
    monkeypatch.setattr(app, "add_pair_similarities", lambda run, reference: run)
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    )
    test.session_state["active_run"] = str(path)
    test.session_state[f"results-{run['run_id']}"] = {
        "selection": {"rows": [1], "columns": []},
    }
    test.run()
    next(
        button
        for button in test.button
        if button.label == "Choose a different correct match"
    ).click()
    test.run()
    assert not test.exception
    assert not test.error
    for label, value in (
        ("Filter suburb (exact)", "brunswick"),
        ("Filter postcode (exact)", "3056"),
        ("Filter state (exact)", "vic"),
        ("Address contains", "wrong"),
    ):
        next(
            field
            for field in test.text_input
            if field.label == label and field.proto.form_id.startswith("correct-match-")
        ).set_value(value)
    next(button for button in test.button if button.label == "Find addresses").click()
    test.run()
    assert not test.exception
    assert not test.error
    selector = next(
        field for field in test.selectbox if field.label == "Correct reference address"
    )
    assert selector.options == ["Select an address", "WRONG (ID 2)"]
    selector.set_value("2")
    test.run()
    next(
        button for button in test.button if button.label == "Save correct match"
    ).click()
    test.run()
    assert not test.exception
    assert not test.error
    proposals = ReviewStore(app.RUNS / "reviews.sqlite3").latest("dataset-checksum")
    proposal = proposals["1"]
    assert proposal["acceptable"] == [
        {
            "address": "WRONG",
            "reference_id": None,
            "locality": None,
            "postcode": None,
        }
    ]
    assert proposal["label_status"] == "needs_review"
    assert proposal["evidence"] == ""
    assert file_hash(path) == before
    displayed = test.dataframe[0].value
    assert displayed.iloc[1]["correct_address"] == "WRONG"
    assert app.reviewed_run(run, proposals)["rows"][1]["agreement"]
    assert run["rows"][1]["case"]["acceptable"][0]["address"] == "CORRECT"
    assert run["rows"][1]["selected"]["address"] == "WRONG"
    reopened = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    )
    reopened.session_state["active_run"] = str(path)
    reopened.run()
    assert reopened.dataframe[0].value.iloc[1]["correct_address"] == "WRONG"
    assert not any(field.label == "Filter suburb (exact)" for field in test.text_input)


def test_result_review_rejects_changed_or_unapproved_reference_snapshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    models = tmp_path / "whereabouts/models"
    models.mkdir(parents=True)
    reference = models / "reference.db"
    with duckdb.connect(str(reference)) as con:
        con.execute("CREATE TABLE addresses AS SELECT 'ORIGINAL' AS address")
    run = {"database": {"path": str(reference), "sha256": file_hash(reference)}}
    approved = app.approved_reference_databases()
    assert app.run_reference(run, approved) == reference.resolve()
    with duckdb.connect(str(reference)) as con:
        con.execute("UPDATE addresses SET address = 'CHANGED'")
    with pytest.raises(ValueError, match="differs"):
        app.run_reference(run, approved)
    outside = tmp_path / "external.db"
    outside.write_bytes(reference.read_bytes())
    with pytest.raises(ValueError, match="Select a reference database"):
        app.run_reference(
            {"database": {"path": str(outside), "sha256": file_hash(outside)}},
            approved,
        )


def test_pair_similarity_columns_score_expected_and_predicted_references(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whereabouts.evaluation import reference as reference_module

    monkeypatch.setattr(
        reference_module,
        "load_libraries",
        lambda con: con.execute("CREATE MACRO unaccent(value) AS strip_accents(value)"),
    )
    reference = tmp_path / "reference.db"
    with duckdb.connect(str(reference)) as con:
        con.execute("""
            CREATE TABLE addrtext_with_detail AS
            SELECT * FROM (VALUES
                (1, '115 SYDNEY RD BRUNSWICK VIC 3056', ['115', '3056']),
                (2, '115 OTHER ST BRUNSWICK VIC 3056', ['115', '3056'])
            ) AS t(addr_id, addr, numeric_tokens)
        """)
        con.execute("""
            ALTER TABLE addrtext_with_detail ADD COLUMN address_label VARCHAR;
            UPDATE addrtext_with_detail SET address_label = addr;
            ALTER TABLE addrtext_with_detail ADD COLUMN suburb VARCHAR;
            ALTER TABLE addrtext_with_detail ADD COLUMN state VARCHAR;
            ALTER TABLE addrtext_with_detail ADD COLUMN postcode VARCHAR;
            ALTER TABLE addrtext_with_detail ADD COLUMN latitude DOUBLE;
            ALTER TABLE addrtext_with_detail ADD COLUMN longitude DOUBLE;
        """)
    cases = [
        EvaluationCase(
            "one",
            "115 Sydney Rd Brunswick",
            [
                AcceptableMatch(reference_id="1"),
                AcceptableMatch(reference_id="2"),
            ],
        ),
        EvaluationCase(
            "two", "115 Sydney Rd Brunswick", [AcceptableMatch(address="MISSING")]
        ),
    ]
    run = {
        "config": {"how": "standard"},
        "rows": [
            score_case(
                cases[0],
                [
                    {
                        "address": "115 OTHER ST BRUNSWICK VIC 3056",
                        "reference_id": "2",
                        "score": 0.8,
                    }
                ],
                0.5,
            ),
            score_case(cases[1], [], 0.5),
        ],
    }
    before = dict(run["rows"][0])
    scored = app.add_pair_similarities(run, reference)
    frame = app.result_frame(scored)
    assert frame.iloc[0]["correct_similarity"] == 0.5
    assert frame.iloc[0]["matched_similarity"] == pytest.approx(1 / 6)
    assert pd.isna(frame.iloc[1]["correct_similarity"])
    assert pd.isna(frame.iloc[1]["matched_similarity"])
    assert run["rows"][0] == before


@pytest.mark.parametrize("substring", ["lot", "TEST", "st"])
def test_reference_lookup_tab_works_without_an_evaluation_and_reports_invalid_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    substring: str,
) -> None:
    monkeypatch.setattr(app, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(app, "ROOT", tmp_path)
    models = tmp_path / "whereabouts/models"
    (models / "nested").mkdir(parents=True)
    with duckdb.connect(str(models / "nested/reference.db")) as con:
        con.execute("""
            CREATE TABLE addrtext_with_detail AS
            SELECT i AS addr_id, 'LOT 15 TEST ST' AS address_label, 'BRUNSWICK' AS suburb
            FROM range(1, 102) AS t(i)
        """)
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    ).run()
    next(
        field for field in test.text_input if field.label == "Address contains"
    ).set_value(substring)
    assert not any("Lot number" in field.label for field in test.text_input)
    next(
        field for field in test.text_input if field.label == "Suburb (exact)"
    ).set_value("brunswick")
    next(
        button for button in test.button if button.label == "Search reference database"
    ).click()
    test.run()
    assert not test.exception
    assert not test.error
    assert (
        test.metric[0].label == "Matching reference addresses"
        and test.metric[0].value == "101"
    )
    assert test.dataframe[0].value["reference_id"].tolist() == list(range(1, 101))
    next(button for button in test.button if button.label == "Next lookup page").click()
    test.run()
    assert not test.exception
    assert test.dataframe[0].value["reference_id"].tolist() == [101]
    next(
        button for button in test.button if button.label == "Previous lookup page"
    ).click()
    test.run()
    assert test.dataframe[0].value["reference_id"].tolist() == list(range(1, 101))
    for field in test.text_input:
        if field.label in ("Address contains", "Suburb (exact)"):
            field.set_value("")
    next(
        button for button in test.button if button.label == "Search reference database"
    ).click()
    test.run()
    assert not test.exception
    assert "at least one" in test.error[0].value
    assert not test.dataframe


def test_approved_registry_includes_nested_snapshots_and_excludes_escaping_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    models = tmp_path / "whereabouts/models"
    nested = models / "snapshots"
    nested.mkdir(parents=True)
    reference = models / "reference.db"
    reference.write_bytes(b"snapshot")
    alternate = nested / "alternate.db"
    alternate.write_bytes(b"alternate")
    alias = models / "alias.db"
    alias.symlink_to(reference)
    external = tmp_path / "external.db"
    external.write_bytes(b"external snapshot")
    sibling = models.with_name("models-other")
    sibling.mkdir()
    (sibling / "reference.db").write_bytes(b"sibling snapshot")
    (models / "escape.db").symlink_to(external)
    (models / "dangling.db").symlink_to(tmp_path / "missing.db")
    (models / "external-directory").symlink_to(sibling, target_is_directory=True)
    (models / "wrong.txt").write_bytes(b"not a database")
    (models / "directory.db").mkdir()
    approved = app.approved_reference_databases()
    assert set(approved.values()) == {reference, alternate, alias}
    assert {app.resolve_reference(key, approved) for key in approved} == {
        reference,
        alternate,
    }
    for value in (str(external), str(reference), "../external.db", "unknown", [], 42):
        with pytest.raises(ValueError, match="Unknown"):
            app.resolve_reference(value, approved)
    with pytest.raises(ValueError, match="Select"):
        app.resolve_reference(None, approved)


@pytest.mark.parametrize("replacement", ["removed", "escaping_symlink"])
def test_registry_entry_is_revalidated_before_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    models = tmp_path / "whereabouts/models"
    models.mkdir(parents=True)
    reference = models / "reference.db"
    reference.write_bytes(b"snapshot")
    approved = app.approved_reference_databases()
    reference.unlink()
    if replacement == "escaping_symlink":
        external = tmp_path / "external.db"
        external.write_bytes(b"external snapshot")
        reference.symlink_to(external)
    with pytest.raises((ValueError, OSError)):
        app.resolve_reference(next(iter(approved)), approved)


@pytest.mark.parametrize("cache_kind", ["legacy", "unknown", "removed", "remapped"])
def test_cached_lookup_rejects_stale_database_selections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache_kind: str,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "RUNS", tmp_path / "runs")
    models = tmp_path / "whereabouts/models"
    models.mkdir(parents=True)
    reference = models / "reference.db"
    with duckdb.connect(str(reference)) as con:
        con.execute("""
            CREATE TABLE addrtext_with_detail AS
            SELECT 1 AS addr_id, 'LOT 15 TEST ST' AS address_label, 'BRUNSWICK' AS suburb
        """)
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    ).run()
    next(
        field for field in test.text_input if field.label == "Address contains"
    ).set_value("15")
    next(
        button for button in test.button if button.label == "Search reference database"
    ).click()
    test.run()
    assert not test.exception
    assert len(test.dataframe) == 1
    saved = test.session_state["reference_lookup"]
    if cache_kind == "legacy":
        test.session_state["reference_lookup"] = {"database": reference}
    elif cache_kind == "unknown":
        saved["database_id"] = "../external.db"
    elif cache_kind == "removed":
        reference.unlink()
    else:
        alternate = models / "alternate.db"
        alternate.write_bytes(b"replacement snapshot")
        reference.unlink()
        reference.symlink_to(alternate)
    test.run()
    assert not test.exception
    assert test.error
    assert not test.dataframe
    assert "reference_lookup" not in test.session_state


@pytest.mark.parametrize("lookup", [False, True])
def test_app_rejects_unknown_ids_before_evaluation_or_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lookup: bool,
) -> None:
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "RUNS", tmp_path / "runs")
    models = tmp_path / "whereabouts/models"
    models.mkdir(parents=True)
    (models / "reference.db").write_bytes(b"snapshot")
    examples = tmp_path / "example_data"
    examples.mkdir()
    (examples / "input.csv").write_text("input_address,best_match\nINPUT,CORRECT\n")

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("An unapproved path reached database lookup or evaluation")

    monkeypatch.setattr(app, "lookup_reference", forbidden)
    monkeypatch.setattr(app, "run_version", forbidden)
    choose = app.choose_reference

    def unknown_selection(
        label: str, databases: dict[str, Path], key: str
    ) -> str | None:
        if key == ("lookup-database" if lookup else "match-database"):
            return "../external.db"
        return choose(label, databases, key)

    monkeypatch.setattr(app, "choose_reference", unknown_selection)
    test = AppTest.from_string(
        "from whereabouts.evaluation.streamlit_app import main\nmain()"
    ).run()
    button_label = "Search reference database" if lookup else "Match addresses"
    next(button for button in test.button if button.label == button_label).click()
    test.run()
    assert not test.exception
    assert "Unknown reference database selection" in test.error[0].value
