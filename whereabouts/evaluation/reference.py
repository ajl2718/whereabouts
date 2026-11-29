from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re

import duckdb
import pandas as pd

from ..matching_queries import (
    create_pair_scoring_pipeline,
    load_libraries,
    register_functions,
)
from .dataset import AcceptableMatch, normalize


@dataclass(frozen=True)
class ReferenceFilters:
    street_number: str = ""
    lot_number: str = ""
    street_name: str = ""
    suburb: str = ""
    postcode: str = ""
    state: str = ""
    address_substring: str = ""


@dataclass(frozen=True)
class ReferencePage:
    rows: pd.DataFrame
    total: int


def label_pattern(value: str) -> str:
    phrase = r"\s+".join(re.escape(token) for token in normalize(value).split())
    return rf"(^|[^\p{{L}}\p{{N}}]){phrase}([^\p{{L}}\p{{N}}]|$)"


def lookup_reference(
    database: Path,
    filters: ReferenceFilters,
    page: int = 0,
    page_size: int = 100,
) -> ReferencePage:
    if database.suffix != ".db" or not database.is_file():
        raise ValueError("Select an existing local .db reference snapshot")
    if type(page) is not int or page < 0 or type(page_size) is not int or page_size < 1:
        raise ValueError(
            "Lookup page must be nonnegative and page size must be positive"
        )
    values = {
        name: normalize(getattr(filters, name))
        for name in (
            "street_number",
            "lot_number",
            "street_name",
            "suburb",
            "postcode",
            "state",
            "address_substring",
        )
    }
    if not any(values.values()):
        raise ValueError("Enter at least one reference lookup filter")
    with duckdb.connect(str(database.resolve()), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "addrtext_with_detail" not in tables:
            raise ValueError("Reference snapshot does not contain addrtext_with_detail")
        columns = {
            row[0].lower()
            for row in con.execute("DESCRIBE addrtext_with_detail").fetchall()
        }
        if "addr_id" not in columns or not columns.intersection(
            {"address_label", "addr"}
        ):
            raise ValueError("Reference lookup requires address IDs and address labels")
        label = "address_label" if "address_label" in columns else "addr"
        suburb = "suburb" if "suburb" in columns else "locality_name"
        if suburb not in columns:
            raise ValueError("Reference lookup requires suburb or locality_name")
        conditions, parameters = [], []
        for name in ("street_number", "lot_number", "street_name"):
            if values[name]:
                term = f"LOT {values[name]}" if name == "lot_number" else values[name]
                conditions.append(f"regexp_matches(upper({label}), ?)")
                parameters.append(label_pattern(term))
        if values["suburb"]:
            conditions.append(
                rf"regexp_replace(trim(upper({suburb})), '\s+', ' ', 'g') = ?"
            )
            parameters.append(values["suburb"])
        for name in ("postcode", "state"):
            if values[name]:
                if name not in columns:
                    raise ValueError(f"Reference lookup requires a {name} column")
                conditions.append(
                    rf"regexp_replace(trim(upper(cast({name} AS VARCHAR))), '\s+', ' ', 'g') = ?"
                )
                parameters.append(values[name])
        if values["address_substring"]:
            address = "addr" if "addr" in columns else label
            conditions.append(
                rf"contains(regexp_replace(trim(upper({address})), '\s+', ' ', 'g'), ?)"
            )
            parameters.append(values["address_substring"])
        where = " AND ".join(conditions)
        count_row = con.execute(
            f"SELECT count(*) FROM addrtext_with_detail WHERE {where}", parameters
        ).fetchone()
        if count_row is None:
            raise ValueError("Reference lookup did not return a result count")
        total = count_row[0]
        offset = page * page_size
        if page and offset >= total:
            raise ValueError(
                "This result page no longer exists; search the reference database again"
            )
        details = [
            name if name in columns else f"NULL AS {name}"
            for name in ("state", "postcode", "latitude", "longitude")
        ]
        address = "addr" if "addr" in columns else label
        rows = con.execute(
            f"""
                SELECT addr_id AS reference_id, {label} AS address, {address} AS addr, {suburb} AS suburb,
                       {", ".join(details)}
                FROM addrtext_with_detail WHERE {where}
                ORDER BY addr_id LIMIT ? OFFSET ?
            """,
            [*parameters, page_size, offset],
        ).fetchdf()
    return ReferencePage(rows, total)


def score_reference_pairs(
    database: Path,
    how: str,
    pairs: list[tuple[str, AcceptableMatch]],
) -> list[float | None]:
    """Use the algorithm's raw scorer for explicit pairs, even outside its candidate set."""
    if database.suffix != ".db" or not database.is_file():
        raise ValueError("Select an existing local .db reference snapshot")
    if not pairs:
        return []
    with duckdb.connect() as con:
        path = str(database.resolve()).replace("'", "''")
        con.execute(f"ATTACH DATABASE '{path}' AS remote (READ_ONLY)")
        register_functions(con)
        if how == "standard":
            load_libraries(con)
        columns = {
            row[0].lower()
            for row in con.execute("DESCRIBE remote.addrtext_with_detail").fetchall()
        }
        label = "address_label" if "address_label" in columns else "addr"
        address = "addr" if "addr" in columns else label
        inputs = pd.DataFrame(
            {
                "address_id": range(1, len(pairs) + 1),
                "address": [address for address, _ in pairs],
            }
        )
        expected = pd.DataFrame(
            {
                "address_id": range(1, len(pairs) + 1),
                "reference_id": [match.reference_id for _, match in pairs],
                "label": [
                    normalize(match.address) if match.address else None
                    for _, match in pairs
                ],
            }
        )
        inputs["address"] = inputs["address"].astype(object)
        expected["reference_id"] = expected["reference_id"].astype(object)
        expected["label"] = expected["label"].astype(object)
        con.register("input_addresses", inputs)
        con.register("pair_labels", expected)
        con.execute(rf"""
            CREATE TEMP TABLE evaluation_pairs AS
            SELECT p.address_id AS address_id1, r.addr_id AS address_id2
            FROM pair_labels p INNER JOIN remote.addrtext_with_detail r ON
                cast(r.addr_id AS VARCHAR) = cast(p.reference_id AS VARCHAR)
            WHERE p.reference_id IS NOT NULL
            UNION
            SELECT p.address_id AS address_id1, r.addr_id AS address_id2
            FROM pair_labels p INNER JOIN remote.addrtext_with_detail r ON
                regexp_replace(trim(upper(r.{label})), '\s+', ' ', 'g') = cast(p.label AS VARCHAR)
            WHERE p.reference_id IS NULL AND p.label IS NOT NULL
            UNION
            SELECT p.address_id AS address_id1, r.addr_id AS address_id2
            FROM pair_labels p INNER JOIN remote.addrtext_with_detail r ON
                regexp_replace(trim(upper(r.{address})), '\s+', ' ', 'g') = cast(p.label AS VARCHAR)
            WHERE p.reference_id IS NULL AND p.label IS NOT NULL
        """)
        frame = create_pair_scoring_pipeline(con, how).execute()
    scores: list[float | None] = [None] * len(pairs)
    for row in frame.to_dict("records"):
        if pd.isna(row["similarity"]):
            continue
        score = float(row["similarity"])
        if not math.isfinite(score):
            raise ValueError("Algorithm returned a nonfinite pair similarity")
        index = int(row["address_id1"]) - 1
        previous = scores[index]
        scores[index] = score if previous is None else max(previous, score)
    return scores
