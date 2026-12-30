#!/usr/bin/env python3
"""Build the single Miltazim ayah-reference SQLite database.

Method:
- Hafs/Kufi is the reference numbering.
- For Warsh, Qalun, and Douri, match the actual project SQLite ayah texts
  against Hafs by character-level alignment after conservative normalization.
- A source ayah may produce multiple rows when it spans multiple Hafs ayahs.
- No fixed numeric offset and no external generated mapping is used.

Runtime database:
  ayah_mapping.sqlite

Schema:
  metadata
  editions
  ayah_hafs_map
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

EDITIONS = (
    (1, "hafs-6236", "hafs", "input/hafs/quran.sqlite", 6236),
    (2, "warsh-6214", "warsh", "input/warsh/quran.sqlite", 6214),
    (3, "qalun-6214", "qalun", "input/qalun/quran.sqlite", 6214),
    (4, "douri-6217", "douri", "input/douri/quran.sqlite", 6217),
)

NORMALIZATION_VERSION = "arabic-letters-no-alef-hamza-v2"
MIN_SHARED_LETTERS = 3

IGNORED_LETTERS = set("ءأإآٱا")
TRANSLATION = {"ى": "ي", "ئ": "ي", "ے": "ي", "ۓ": "ي", "ی": "ي", "ؤ": "و", "ة": "ه",
               "ک": "ك", "ڢ": "ف", "ڧ": "ق", "ࢻ": "ف", "ࢼ": "ق", "ࢽ": "ن", "ں": "ن"}


def normalize_text(text: str) -> str:
    """Keep base letters only (drops marks, digits, spaces, alef and hamza)."""
    return "".join(
        TRANSLATION.get(c, c)
        for c in unicodedata.normalize("NFKC", text)
        if unicodedata.category(c) == "Lo" and c not in IGNORED_LETTERS
    )


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_ayahs(db_path: Path, surah: int) -> list[tuple[int, str]]:
    with sqlite3.connect(db_path) as con:
        rows = con.execute(
            "SELECT ayah, text FROM ayat WHERE surah = ? ORDER BY ayah", (surah,)
        ).fetchall()
    return [(int(ayah), normalize_text(str(text))) for ayah, text in rows]


def load_counts(db_path: Path) -> dict[int, int]:
    with sqlite3.connect(db_path) as con:
        rows = con.execute(
            "SELECT surah, COUNT(*) FROM ayat GROUP BY surah ORDER BY surah"
        ).fetchall()
    counts = {int(s): int(c) for s, c in rows}
    if set(counts) != set(range(1, 115)):
        raise ValueError(f"{db_path}: expected exactly 114 surahs")
    return counts


def align_source_to_hafs(
    source_rows: list[tuple[int, str]],
    hafs_rows: list[tuple[int, str]],
    *,
    skip_hafs_first_ayah: bool,
) -> list[tuple[int, list[int]]]:
    """Return (source_ayah, [hafs_ayah...]) by counting the letters they share.

    Ayah numbers and boundaries come only from the SQLite rows. A Hafs ayah is
    linked when at least MIN_SHARED_LETTERS letters of it (or half of the
    shorter of the two ayahs) align inside the source ayah, so a stray letter
    at a boundary never creates a link.
    """
    target_rows = hafs_rows[1:] if skip_hafs_first_ayah else hafs_rows
    if not source_rows or not target_rows:
        raise ValueError("Cannot align empty ayah sets")

    source = "".join(text for _, text in source_rows)
    target = "".join(text for _, text in target_rows)
    source_owner = [ayah for ayah, text in source_rows for _ in text]
    target_owner = [ayah for ayah, text in target_rows for _ in text]
    source_len = {ayah: len(text) for ayah, text in source_rows}
    target_len = {ayah: len(text) for ayah, text in target_rows}

    shared: dict[int, Counter] = defaultdict(Counter)
    matcher = SequenceMatcher(None, target, source, autojunk=False)
    for t_start, s_start, size in matcher.get_matching_blocks():
        for k in range(size):
            shared[source_owner[s_start + k]][target_owner[t_start + k]] += 1

    results: list[tuple[int, list[int]]] = []
    for ayah, _ in source_rows:
        refs = sorted(
            hafs
            for hafs, n in shared[ayah].items()
            if n >= min(MIN_SHARED_LETTERS, source_len[ayah], target_len[hafs])
            or n >= 0.5 * min(source_len[ayah], target_len[hafs])
        )
        if not refs:
            raise ValueError(f"No Hafs correspondence for source {ayah}")
        results.append((ayah, refs))
    return results


def build(project_root: Path, output_path: Path, report_path: Path | None) -> dict:
    source_paths = {}
    source_counts: dict[str, dict[int, int]] = {}
    for _, key, _, rel, _ in EDITIONS:
        path = project_root / rel
        counts = load_counts(path)
        total = sum(counts.values())
        if not key.endswith(f"-{total}"):
            raise ValueError(f"{key}: edition key does not match {total} ayahs in {rel}")
        source_paths[key] = path
        source_counts[key] = counts

    rows: list[tuple[int, int, int, int]] = []
    multi_refs: list[dict] = []

    # Hafs identity mapping.
    for surah in range(1, 115):
        for ayah in range(1, source_counts["hafs-6236"][surah] + 1):
            rows.append((1, surah, ayah, ayah))

    for edition_id, key, rawi, _, _ in EDITIONS[1:]:
        source_path = source_paths[key]
        for surah in range(1, 115):
            source_rows = load_ayahs(source_path, surah)
            hafs_rows = load_ayahs(source_paths["hafs-6236"], surah)
            mapping = align_source_to_hafs(
                source_rows,
                hafs_rows,
                skip_hafs_first_ayah=(surah == 1),
            )
            if len(mapping) != source_counts[key][surah]:
                raise ValueError(f"{key} {surah}: mapping count mismatch")
            for source_ayah, hafs_refs in mapping:
                for hafs_ayah in hafs_refs:
                    rows.append((edition_id, surah, source_ayah, hafs_ayah))
                if len(hafs_refs) > 1:
                    multi_refs.append(
                        {"edition": key, "surah": surah, "ayah": source_ayah, "hafs_ayahs": hafs_refs}
                    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    # Set page size before creating tables. No secondary index is needed because
    # the WITHOUT ROWID primary key starts with (edition_id, surah, ayah).
    con = sqlite3.connect(output_path)
    try:
        con.execute("PRAGMA page_size=1024")
        con.execute("PRAGMA auto_vacuum=NONE")
        con.executescript(
            """
            CREATE TABLE metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;

            CREATE TABLE editions (
                edition_id INTEGER PRIMARY KEY,
                edition_key TEXT NOT NULL UNIQUE,
                rawi TEXT NOT NULL,
                ayah_count INTEGER NOT NULL,
                reference TEXT NOT NULL
            ) WITHOUT ROWID;

            CREATE TABLE ayah_hafs_map (
                edition_id INTEGER NOT NULL,
                surah INTEGER NOT NULL,
                ayah INTEGER NOT NULL,
                hafs_ayah INTEGER NOT NULL,
                PRIMARY KEY (edition_id, surah, ayah, hafs_ayah),
                FOREIGN KEY (edition_id) REFERENCES editions(edition_id)
            ) WITHOUT ROWID;
            """
        )

        metadata = {
            "schema_version": 1,
            "format": "miltazim-ayah-hafs-map-sqlite",
            "purpose": "Runtime lookup from all four project Quran editions to Hafs/Kufi-keyed tafsir and attachments.",
            "reference": "hafs-kufi",
            "algorithm": "shared-letter-alignment",
            "normalization": NORMALIZATION_VERSION,
            "source_method": "Match project SQLite ayah texts to Hafs; no numeric offsets and no external mapping tables.",
            "runtime_file": "ayah_mapping.sqlite",
            "multi_reference_rule": "Multiple rows with the same edition/surah/ayah represent multiple Hafs references.",
        }
        for k, v in metadata.items():
            con.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", (k, str(v)))

        con.executemany(
            "INSERT INTO editions(edition_id, edition_key, rawi, ayah_count, reference) VALUES (?, ?, ?, ?, ?)",
            [
                (edition_id, key, rawi, sum(source_counts[key].values()), "hafs-kufi")
                for edition_id, key, rawi, _, _ in EDITIONS
            ],
        )
        con.executemany(
            "INSERT INTO ayah_hafs_map(edition_id, surah, ayah, hafs_ayah) VALUES (?, ?, ?, ?)",
            rows,
        )
        con.commit()
        con.execute("VACUUM")
    finally:
        con.close()

    report = {
        "format": "miltazim-ayah-hafs-map-build-report",
        "runtime_file": "ayah_mapping.sqlite",
        "runtime_sha256": sha256_file(output_path),
        "runtime_bytes": output_path.stat().st_size,
        "row_count": len(rows),
        "editions": [
            {
                "edition_id": edition_id,
                "edition_key": key,
                "rawi": rawi,
                "ayah_count": sum(source_counts[key].values()),
                "source": rel,
                "sha256": sha256_file(source_paths[key]),
            }
            for edition_id, key, rawi, rel, _ in EDITIONS
        ],
        "multi_reference_ayah_count": len(multi_refs),
        "multi_reference_examples": multi_refs[:50],
        "algorithm": {
            "method": "shared-letter-alignment",
            "normalization": NORMALIZATION_VERSION,
            "min_shared_letters": MIN_SHARED_LETTERS,
            "numeric_offset": False,
        },
    }
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "multi_reference_examples"}, ensure_ascii=False, indent=2))
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, default=Path("output/ayah_mapping/ayah_mapping.sqlite"))
    parser.add_argument("--report", type=Path, default=Path("output/ayah_mapping/ayah_mapping-build-report.json"))
    args = parser.parse_args()
    root = args.project_root.resolve()
    output = args.output if args.output.is_absolute() else root / args.output
    report = args.report if args.report.is_absolute() else root / args.report
    build(root, output, report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
