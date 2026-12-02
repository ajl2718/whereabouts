"""Launch with uv run --extra evaluation streamlit run whereabouts/evaluation/streamlit_app.py."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

import duckdb
import pandas as pd
import streamlit as st

from whereabouts.evaluation.dataset import (
    AcceptableMatch,
    EvaluationCase,
    ReviewStore,
    file_hash,
    import_csv,
)
from whereabouts.evaluation.engine import (
    RunConfig,
    code_identity,
    compare_runs,
    load_run,
    metrics,
    run_filename,
    saved_run_paths,
    score_case,
)
from whereabouts.evaluation.reference import (
    ReferenceFilters,
    lookup_reference,
    score_reference_pairs,
)
from whereabouts.evaluation.versions import (
    AlgorithmVersion,
    load_versions,
    register_version,
    run_version,
)

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "evaluation_runs"


class ErrorAnnotations:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS errors (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, case_id TEXT NOT NULL, error_type TEXT NOT NULL
                )
            """)

    def save(self, run_id: str, case_id: str, error_type: str) -> None:
        with sqlite3.connect(self.path) as con:
            con.execute(
                "INSERT INTO errors(run_id, case_id, error_type) VALUES (?, ?, ?)",
                (run_id, case_id, error_type.strip()),
            )

    def latest(self, run_id: str) -> dict[str, str]:
        with sqlite3.connect(self.path) as con:
            rows = con.execute(
                """
                SELECT case_id, error_type FROM errors WHERE id IN (
                    SELECT max(id) FROM errors WHERE run_id = ? GROUP BY case_id
                )
            """,
                (run_id,),
            ).fetchall()
        return dict(rows)

    def error_types(self) -> list[str]:
        with sqlite3.connect(self.path) as con:
            rows = con.execute("""
                SELECT DISTINCT trim(error_type) AS error_type
                FROM errors WHERE trim(error_type) != ''
                ORDER BY error_type COLLATE NOCASE, error_type
            """).fetchall()
        return [row[0] for row in rows]


def result_frame(run: dict) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "input_address": row["case"]["input_address"],
                "matched_address": row["selected"]["address"]
                if row["selected"]
                else "",
                "matched_similarity": row.get(
                    "matched_similarity",
                    row["selected"]["score"] if row["selected"] else None,
                ),
                "correct_address": " | ".join(
                    match["address"] or match["reference_id"] or match["locality"]
                    for match in row["case"]["acceptable"]
                ),
                "correct_similarity": row.get(
                    "correct_similarity",
                    row["candidates"][row["acceptable_rank"] - 1]["score"]
                    if row["acceptable_rank"] is not None
                    else None,
                ),
            }
            for row in run["rows"]
        ]
    )


def reviewed_run(run: dict, proposals: dict[str, dict]) -> dict:
    rows = [
        {
            **row,
            **score_case(
                EvaluationCase.from_dict(proposals[row["case"]["case_id"]]),
                row["candidates"],
                run["config"]["threshold"],
            ),
        }
        if row["case"]["case_id"] in proposals
        else dict(row)
        for row in run["rows"]
    ]
    return {**run, "rows": rows, "metrics": metrics(rows)}


@st.cache_data(show_spinner=False)
def cached_reference_hash(identity: tuple[str, int, int, int, int]) -> str:
    return file_hash(Path(identity[0]))


def run_reference(run: dict, models: dict[str, Path]) -> Path:
    snapshot = run.get("database", {})
    if not snapshot.get("path") or not snapshot.get("sha256"):
        raise ValueError("Saved run lacks reference snapshot metadata")
    expected = Path(snapshot["path"]).resolve()
    database_id = next(
        (key for key, path in models.items() if path.resolve() == expected), None
    )
    reference = resolve_reference(database_id, models)
    if cached_reference_hash(reference_identity(reference)) != snapshot["sha256"]:
        raise ValueError("Reference snapshot differs from the saved run")
    return reference


@st.cache_data(show_spinner=False)
def cached_pair_scores(
    identity: tuple[str, int, int, int, int],
    how: str,
    source_hash: str,
    pairs: tuple[tuple[str, str | None, str | None], ...],
) -> list[float | None]:
    logger.debug("Scoring %s pairs with source fingerprint %s", how, source_hash)
    return score_reference_pairs(
        Path(identity[0]),
        how,
        [
            (address, AcceptableMatch(address=label, reference_id=reference_id))
            for address, label, reference_id in pairs
        ],
    )


def add_pair_similarities(run: dict, reference: Path) -> dict:
    if run["config"].get("pipeline"):
        raise ValueError("Pair similarity diagnostics do not support custom pipelines")
    pairs = []
    positions = []
    for row in run["rows"]:
        address = row["case"]["input_address"]
        expected_positions = []
        for match in row["case"]["acceptable"]:
            if match["address"] or match["reference_id"]:
                expected_positions.append(len(pairs))
                pairs.append((address, match["address"], match["reference_id"]))
        selected = row["selected"]
        matched_position = None
        if selected is not None:
            matched_position = len(pairs)
            pairs.append((address, selected["address"], selected["reference_id"]))
        positions.append((expected_positions, matched_position))
    identity = reference_identity(reference)
    scores = cached_pair_scores(
        identity, run["config"]["how"], code_identity()["package_sha256"], tuple(pairs)
    )
    if reference_identity(reference) != identity:
        raise ValueError("Reference snapshot changed while scoring pairs")
    rows = []
    for row, (expected_positions, matched_position) in zip(
        run["rows"], positions, strict=True
    ):
        expected_scores = [
            scores[index] for index in expected_positions if scores[index] is not None
        ]
        rows.append(
            {
                **row,
                "correct_similarity": max(expected_scores) if expected_scores else None,
                "matched_similarity": scores[matched_position]
                if matched_position is not None
                else None,
            }
        )
    return {**run, "rows": rows}


def save_correct_match(run: dict, row: dict, match: dict) -> None:
    case = EvaluationCase.from_dict(row["case"])
    if pd.isna(match["addr"]) or not str(match["addr"]).strip():
        raise ValueError("The selected reference has no matching address label")
    acceptable = AcceptableMatch(
        address=str(match["addr"]),
        locality=str(match["suburb"]) if case.precision == "locality" else None,
        postcode=str(match["postcode"])
        if case.precision == "locality" and pd.notna(match["postcode"])
        else None,
    )
    proposal = replace(
        case,
        acceptable=[acceptable],
        label_status="needs_review",
        evidence="",
        expect_abstention=False,
    )
    ReviewStore(RUNS / "reviews.sqlite3").save(run["dataset"]["sha256"], proposal)


def dismiss_correct_match_dialog() -> None:
    st.session_state.pop("correct_match_target", None)


@st.dialog(
    "Select the correct match", width="large", on_dismiss=dismiss_correct_match_dialog
)
def correct_match_dialog(run: dict, row: dict, models: dict[str, Path]) -> None:
    case_id = row["case"]["case_id"]
    key = f"correct-match-{run['run_id']}-{case_id}"
    st.write(f"Input address: {row['case']['input_address']}")
    st.caption(
        "Choose an expected label, not a replacement prediction. "
        "The proposal remains unverified and does not modify the CSV or original run."
    )
    try:
        reference = run_reference(run, models)
        identity = reference_identity(reference)
        with st.form(f"{key}-filters"):
            left, right = st.columns(2)
            suburb = left.text_input("Filter suburb (exact)")
            postcode = right.text_input("Filter postcode (exact)")
            state = left.text_input("Filter state (exact)")
            substring = right.text_input("Address contains")
            search = st.form_submit_button("Find addresses")
        if search:
            st.session_state.pop(key, None)
            filters = ReferenceFilters(
                suburb=suburb,
                postcode=postcode,
                state=state,
                address_substring=substring,
            )
            result = lookup_reference(reference, filters)
            st.session_state[key] = {
                "identity": identity,
                "filters": filters,
                "page": 0,
                "result": result,
            }
        saved = st.session_state.get(key)
        if not saved:
            return
        if saved["identity"] != identity:
            st.session_state.pop(key, None)
            raise ValueError("Reference snapshot changed; search again")
        result, page = saved["result"], saved["page"]
        st.caption(
            f"{result.total} matching addresses. All nonempty filters are combined with AND."
        )
        if not result.total:
            st.info("No reference addresses agree with these filters.")
            return
        previous, following = st.columns(2)
        back = previous.button("Previous address page", disabled=page == 0)
        forward = following.button(
            "Next address page", disabled=(page + 1) * 100 >= result.total
        )
        if back or forward:
            page += 1 if forward else -1
            result = lookup_reference(reference, saved["filters"], page=page)
            saved.update({"page": page, "result": result})
        records = {
            str(record["reference_id"]): record
            for record in result.rows.to_dict("records")
        }
        st.dataframe(result.rows, hide_index=True, width="stretch")
        search_id = hashlib.sha256(
            repr((identity, saved["filters"], page)).encode()
        ).hexdigest()
        selected = st.selectbox(
            "Correct reference address",
            [None, *records],
            format_func=lambda value: (
                f"{records[value]['address']} (ID {value})"
                if value
                else "Select an address"
            ),
            key=f"{key}-selection-{search_id}",
        )
        if (
            st.button("Save correct match", disabled=selected is None)
            and selected is not None
        ):
            if (
                run_reference(run, approved_reference_databases()) != reference
                or reference_identity(reference) != identity
            ):
                raise ValueError("Reference snapshot changed; search again")
            save_correct_match(run, row, records[selected])
            st.session_state.pop(key, None)
            dismiss_correct_match_dialog()
            st.rerun()
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        duckdb.Error,
        sqlite3.Error,
    ) as exc:
        show_error(exc)


def error_counts(run: dict, annotations: dict[str, str]) -> Counter[str]:
    return Counter(
        annotations.get(row["case"]["case_id"], "").strip() or "Unclassified"
        for row in run["rows"]
        if not row["agreement"]
    )


def show_error(exc: Exception) -> None:
    logger.exception("Streamlit evaluation operation failed")
    st.error(str(exc))


def choose_run(label: str, paths: list[Path], key: str) -> Path | None:
    return st.selectbox(
        label,
        [None, *paths],
        format_func=lambda p: p.stem if p else "Select a saved run",
        key=key,
    )


def approve_reference(reference: Path) -> Path:
    safe_root = (ROOT / "whereabouts/models").resolve()
    resolved = reference.resolve(strict=True)
    if not resolved.is_relative_to(safe_root):
        raise ValueError(f"Reference database path must be within {safe_root}")
    if resolved.suffix != ".db" or not resolved.is_file():
        raise ValueError("Reference database must be an existing .db file")
    return safe_root / resolved.relative_to(safe_root)


def approved_reference_databases() -> dict[str, Path]:
    safe_root = (ROOT / "whereabouts/models").resolve()
    databases = {}
    for reference in sorted(safe_root.rglob("*.db")):
        try:
            approve_reference(reference)
        except (ValueError, OSError) as exc:
            logger.warning(
                "Excluding unapproved reference database %s: %s", reference, exc
            )
            continue
        relative = reference.relative_to(safe_root).as_posix()
        databases[hashlib.sha256(relative.encode()).hexdigest()] = reference
    return databases


def resolve_reference(database_id: str | None, databases: dict[str, Path]) -> Path:
    if database_id is None:
        raise ValueError("Select a reference database snapshot")
    if not isinstance(database_id, str) or database_id not in databases:
        raise ValueError("Unknown reference database selection")
    return approve_reference(databases[database_id])


def reference_identity(reference: Path) -> tuple[str, int, int, int, int]:
    stat = reference.stat()
    return str(reference), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def choose_reference(label: str, databases: dict[str, Path], key: str) -> str | None:
    safe_root = (ROOT / "whereabouts/models").resolve()
    if not databases:
        return None
    return st.selectbox(
        label,
        list(databases),
        format_func=lambda value: (
            databases[value].relative_to(safe_root).as_posix()
            if value in databases
            else "Unknown database"
        ),
        key=key,
    )


def reference_lookup_tab(models: dict[str, Path]) -> None:
    st.subheader("Reference address lookup")
    st.caption(
        "Street number and street name search whole tokens/phrases in the address label; "
        "Address contains searches literal substrings anywhere in the address, including its beginning or end. "
        "Suburb is an exact, case-insensitive filter. "
        "All supplied filters must match."
    )
    st.warning(
        "These databases do not retain structured street/lot components. A street-number token can also "
        "be a unit, lot, postcode, or range endpoint. Use the spelling/abbreviations shown in the database; "
        "this is label searching, not address parsing or fuzzy matching."
    )
    database_id = choose_reference(
        "Lookup reference database", models, "lookup-database"
    )
    with st.form("reference-lookup"):
        left, right = st.columns(2)
        street_number = left.text_input("Street number (label token)")
        address_substring = right.text_input("Address contains")
        street_name = left.text_input("Street name (label phrase)")
        suburb = right.text_input("Suburb (exact)")
        search = st.form_submit_button("Search reference database")
    if search:
        st.session_state.pop("reference_lookup", None)
        try:
            reference = resolve_reference(database_id, models)
            identity = reference_identity(reference)
            filters = ReferenceFilters(
                street_number=street_number,
                street_name=street_name,
                suburb=suburb,
                address_substring=address_substring,
            )
            with st.spinner("Searching reference address labels..."):
                result = lookup_reference(reference, filters)
            st.session_state["reference_lookup"] = {
                "database_id": database_id,
                "database_identity": identity,
                "filters": filters,
                "page": 0,
                "result": result,
            }
        except (ValueError, OSError, duckdb.Error) as exc:
            show_error(exc)
    saved = st.session_state.get("reference_lookup")
    if not saved:
        return
    try:
        reference = resolve_reference(saved.get("database_id"), models)
        if reference_identity(reference) != saved.get("database_identity"):
            raise ValueError(
                "Reference snapshot changed; search the reference database again"
            )
    except (ValueError, OSError) as exc:
        st.session_state.pop("reference_lookup", None)
        show_error(exc)
        return
    if saved["database_id"] != database_id:
        st.session_state.pop("reference_lookup", None)
        st.info("Reference database selection changed; search again.")
        return
    result, page = saved["result"], saved["page"]
    st.caption(f"Results from {reference} using {saved['filters']}")
    st.metric("Matching reference addresses", result.total)
    if not result.total:
        st.info("No reference addresses agree with these filters.")
        return
    previous, following = st.columns(2)
    back = previous.button("Previous lookup page", disabled=page == 0)
    forward = following.button(
        "Next lookup page", disabled=(page + 1) * 100 >= result.total
    )
    if back or forward:
        try:
            next_page = page + (1 if forward else -1)
            reference = resolve_reference(saved["database_id"], models)
            if reference_identity(reference) != saved["database_identity"]:
                raise ValueError(
                    "Reference snapshot changed; search the reference database again"
                )
            with st.spinner("Loading reference results..."):
                result = lookup_reference(reference, saved["filters"], page=next_page)
            saved.update({"page": next_page, "result": result})
            st.rerun()
        except (ValueError, OSError, duckdb.Error) as exc:
            show_error(exc)
    st.caption(
        f"Showing {page * 100 + 1}-{page * 100 + len(result.rows)} of {result.total}. "
        "All results are available in pages of 100."
    )
    st.dataframe(result.rows, hide_index=True, width="stretch")


def main() -> None:
    st.set_page_config(page_title="Whereabouts evaluation", layout="wide")
    st.title("Address matching experiments")
    st.caption(
        "Trusted local code only. Pinned revisions execute in separate worktrees and environments."
    )
    RUNS.mkdir(parents=True, exist_ok=True)
    store = ErrorAnnotations(RUNS / "errors.sqlite3")
    reviews = ReviewStore(RUNS / "reviews.sqlite3")
    registry = RUNS / "versions.json"
    try:
        versions = load_versions(registry)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        show_error(exc)
        st.stop()

    with st.sidebar:
        st.header("Algorithm versions")
        selected_version = st.selectbox(
            "Implementation version",
            [None, *versions],
            format_func=lambda v: (
                f"{v.name} ({v.commit[:10]})" if v else "Working copy"
            ),
        )
        with st.expander("Register a pinned revision"):
            st.caption(
                "The revision must already exist locally and contain the worker contract and uv.lock."
            )
            with st.form("register-version"):
                version_name = st.text_input("Version name")
                revision = st.text_input("Full Git commit SHA")
                add = st.form_submit_button("Register version")
            if add:
                try:
                    register_version(
                        ROOT, registry, AlgorithmVersion(version_name, revision)
                    )
                except (ValueError, RuntimeError, OSError) as exc:
                    show_error(exc)
                else:
                    st.rerun()
        if selected_version is None:
            st.caption(
                "Each run preserves a source snapshot, including uncommitted algorithm changes."
            )
        st.caption(
            "Historical environments may need dependency downloads on their first run."
        )

    try:
        models = approved_reference_databases()
    except OSError as exc:
        show_error(exc)
        st.stop()
    if not models:
        st.info("No approved .db snapshots found in whereabouts/models.")
    matching, errors, comparison, lookup = st.tabs(
        ["Match addresses", "Error breakdown", "Compare saved runs", "Reference lookup"]
    )
    with matching:
        options = sorted((ROOT / "example_data").glob("*.csv"))
        default = next(
            (i for i, path in enumerate(options) if path.name == "test_set_au.csv"), 0
        )
        local_csv = (
            st.selectbox(
                "Repository CSV", options, index=default, format_func=lambda p: p.name
            )
            if options
            else None
        )
        upload = st.file_uploader("Or select an input CSV", type=["csv"])
        st.caption(
            "Required columns: input_address and best_match. An uploaded CSV takes precedence."
        )
        database_id = choose_reference(
            "Reference database snapshot", models, "match-database"
        )
        algorithm = st.selectbox(
            "Matching algorithm", ["standard", "skipphrase", "trigram"]
        )
        experiment = st.text_input("Experiment name", value="Baseline")
        settings = st.columns(3)
        threshold = settings[0].number_input(
            "Acceptance threshold", min_value=0.0, max_value=1.0, value=0.5
        )
        top_k = settings[1].number_input(
            "Retained candidates", min_value=1, max_value=50, value=5
        )
        batch_size = settings[2].number_input("Batch size", min_value=1, value=500)
        if st.button("Match addresses", type="primary"):
            try:
                source = local_csv
                if upload is not None:
                    content = upload.getvalue()
                    source = (
                        RUNS / "inputs" / f"{hashlib.sha256(content).hexdigest()}.csv"
                    )
                    source.parent.mkdir(parents=True, exist_ok=True)
                    if not source.exists():
                        source.write_bytes(content)
                if source is None:
                    raise ValueError("Select an input CSV")
                reference = resolve_reference(database_id, models)
                config = RunConfig(
                    "snapshot",
                    how=algorithm,
                    threshold=threshold,
                    top_k=int(top_k),
                    batch_size=int(batch_size),
                    reference_path=str(reference),
                )
                dataset = RUNS / "datasets" / f"{file_hash(source)}.json"
                if not dataset.exists():
                    import_csv(source, dataset)
                with st.spinner("Preparing implementation and matching addresses…"):
                    path = run_version(
                        ROOT, RUNS, dataset, config, experiment, selected_version
                    )
                st.session_state["active_run"] = str(path)
            except (
                ValueError,
                RuntimeError,
                OSError,
                KeyError,
                TypeError,
                UnicodeError,
            ) as exc:
                show_error(exc)

        paths = saved_run_paths(RUNS)
        saved = choose_run("Open a saved run", paths, "open-run")
        if st.button("Load saved run", disabled=saved is None) and saved is not None:
            st.session_state["active_run"] = str(saved)
        active = st.session_state.get("active_run")
        if active:
            try:
                original_run = load_run(Path(active))
                dataset_hash = original_run.get("dataset", {}).get("sha256")
                proposals = reviews.latest(dataset_hash) if dataset_hash else {}
                run = reviewed_run(original_run, proposals)
                try:
                    reference = run_reference(run, models)
                    with st.spinner("Scoring input/reference pairs..."):
                        run = add_pair_similarities(run, reference)
                except (ValueError, OSError, duckdb.Error) as exc:
                    show_error(exc)
                    st.info(
                        "Pair diagnostics are unavailable. Any displayed scores come from retained "
                        "run candidates; blank scores are unavailable, not zero."
                    )
                annotations = store.latest(run["run_id"])
                st.session_state["displayed_run"] = run
                st.subheader(run.get("experiment", run["run_id"]))
                st.caption(f"Algorithm: {run['config']['how']} · Run: {run['run_id']}")
                total = len(run["rows"])
                correct = sum(row["agreement"] for row in run["rows"])
                counts = error_counts(run, annotations)
                distinct = len({label for label in counts if label != "Unclassified"})
                summary = st.columns(5)
                summary[0].metric("Total addresses", total)
                summary[1].metric(
                    "Correctly matched", f"{correct} ({correct / total:.1%})"
                )
                summary[2].metric(
                    "Unmatched / incorrect",
                    f"{total - correct} ({(total - correct) / total:.1%})",
                )
                summary[3].metric("Error types", distinct)
                summary[4].metric(
                    "Geocoding time", f"{run['timing']['measured_seconds']:.3f} s"
                )
                st.caption(
                    "Correct means agreement with the CSV label (case/whitespace normalized), not independently "
                    "verified accuracy. Incorrect includes missing and below-threshold results. "
                    f"Setup: {run['timing']['setup_seconds']:.3f} s; warm-up: "
                    f"{run['timing']['warmup_seconds']:.3f} s; total wall time: "
                    f"{run['timing'].get('wall_seconds', 0):.3f} s."
                )
                frame = result_frame(run)
                st.caption(
                    "Pair similarities use the current implementation of this run's algorithm, without candidate "
                    "retrieval or acceptance filters. Historical implementation scores remain in the original "
                    "run evidence. Correct similarity is the maximum across acceptable reference labels; "
                    "blank means no resolvable reference pair (including locality-only labels or no prediction). "
                    "Saved label proposals update agreement here, not the original run or comparison evidence."
                )

                def shade(row: pd.Series) -> list[str]:
                    color = (
                        "#d4edda" if run["rows"][row.name]["agreement"] else "#f8d7da"
                    )
                    return [f"background-color: {color}; color: #111111"] * len(row)

                selection = st.dataframe(
                    frame.style.apply(shade, axis=1),
                    hide_index=True,
                    width="stretch",
                    on_select="rerun",
                    selection_mode="single-row",
                    key=f"results-{run['run_id']}",
                )
                if selection.selection.rows:
                    index = selection.selection.rows[0]
                    row = run["rows"][index]
                    case_id = row["case"]["case_id"]
                    st.caption(f"Selected input: {row['case']['input_address']}")
                    if st.button(
                        "Choose a different correct match",
                        key=f"choose-correct-{run['run_id']}-{case_id}",
                        disabled=not dataset_hash,
                    ):
                        st.session_state["correct_match_target"] = (
                            run["run_id"],
                            index,
                        )
                    if not row["agreement"]:
                        with st.form(f"annotation-{run['run_id']}-{case_id}"):
                            error_types = ["", *store.error_types()]
                            error_type = st.selectbox(
                                "Error type",
                                error_types,
                                index=error_types.index(annotations.get(case_id, "")),
                                format_func=lambda value: (
                                    value or "Unclassified (clear error type)"
                                ),
                                accept_new_options=True,
                                help="Select a previous type or enter a new one. Select Unclassified to clear it.",
                            )
                            annotate = st.form_submit_button("Save error type")
                        if annotate:
                            store.save(run["run_id"], case_id, error_type)
                            st.rerun()
                    else:
                        st.info("This row agrees with its supplied label.")
                target = st.session_state.get("correct_match_target")
                if target:
                    if target[0] == run["run_id"]:
                        correct_match_dialog(run, run["rows"][target[1]], models)
                    else:
                        dismiss_correct_match_dialog()
                export = {
                    "schema_version": 1,
                    "run": original_run,
                    "label_proposals": proposals,
                    "reviewed_rows": run["rows"],
                    "reviewed_metrics": run["metrics"],
                    "error_annotations": annotations,
                }
                export_stem = Path(run_filename(original_run)).stem
                st.download_button(
                    "Save results (JSON)",
                    json.dumps(export, indent=2, allow_nan=False),
                    file_name=f"{export_stem}.json",
                    mime="application/json",
                )
                csv_frame = frame.assign(
                    correct=[row["agreement"] for row in run["rows"]],
                    error_type=[
                        annotations.get(row["case"]["case_id"], "")
                        for row in run["rows"]
                    ],
                )
                st.download_button(
                    "Save results (CSV)",
                    csv_frame.to_csv(index=False),
                    file_name=f"{export_stem}.csv",
                    mime="text/csv",
                )
                st.caption(
                    f"Run evidence and error annotations are also saved locally under {RUNS}."
                )
            except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
                show_error(exc)

    with errors:
        displayed = st.session_state.get("displayed_run")
        if displayed:
            counts = error_counts(displayed, store.latest(displayed["run_id"]))
            breakdown = pd.DataFrame(
                [
                    {
                        "error_type": label,
                        "count": count,
                        "percent_of_errors": count / sum(counts.values()) * 100,
                    }
                    for label, count in counts.most_common()
                ],
                columns=["error_type", "count", "percent_of_errors"],
            )
            st.dataframe(breakdown, hide_index=True)
            if counts:
                st.bar_chart(breakdown.set_index("error_type")["count"])
            else:
                st.success("All rows agree with their supplied labels.")
        else:
            st.info("Run or load an evaluation first.")

    with comparison:
        baseline = choose_run("Baseline", paths, "baseline")
        challenger = choose_run("Challenger", paths, "challenger")
        if baseline is not None and challenger is not None:
            try:
                before, after = load_run(baseline), load_run(challenger)
                result = compare_runs(before, after)
                changes = []
                for row in result["rows"]:
                    left, right = row["baseline"], row["challenger"]
                    changes.append(
                        {
                            "input_address": left["case"]["input_address"],
                            "baseline_address": left["selected"]["address"]
                            if left["selected"]
                            else "",
                            "challenger_address": right["selected"]["address"]
                            if right["selected"]
                            else "",
                            "baseline_correct": left["agreement"],
                            "challenger_correct": right["agreement"],
                        }
                    )
                regressions = sum(
                    row["baseline_correct"] and not row["challenger_correct"]
                    for row in changes
                )
                improvements = sum(
                    not row["baseline_correct"] and row["challenger_correct"]
                    for row in changes
                )
                st.write(
                    f"Label-agreement improvements: {improvements}; regressions: {regressions}."
                )
                if not result["timing_comparable"]:
                    st.warning(
                        "Timing settings differ: batch size or retained candidate count."
                    )
                st.dataframe(pd.DataFrame(changes), hide_index=True)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                show_error(exc)

    with lookup:
        reference_lookup_tab(models)


if __name__ == "__main__":
    main()
