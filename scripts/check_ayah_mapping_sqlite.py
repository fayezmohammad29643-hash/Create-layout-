#!/usr/bin/env python3
"""Strict validator for the single runtime ayah_mapping.sqlite file."""
from __future__ import annotations

import argparse
import sqlite3
import sys
from difflib import SequenceMatcher
from pathlib import Path

# edition_id: (edition_key, source folder). Ayah numbers come from the SQLite files.
EDITIONS = {
    1: ("hafs-6236", "hafs"),
    2: ("warsh-6214", "warsh"),
    3: ("qalun-6214", "qalun"),
    4: ("douri-6217", "douri"),
}


sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_ayah_mapping_sqlite import load_ayahs  # noqa: E402

SNAP_LETTERS = 2  # spelling noise allowed around a shared ayah end


def refs_from_boundaries(source_rows, hafs_rows):
    """Recompute Hafs refs from where each source ayah ENDS in the Hafs text.

    This is a different rule from the builder (which counts shared letters), so
    a boundary moved in the mapping is caught even if coverage stays complete.
    """
    x = "".join(t for _, t in source_rows)
    h = "".join(t for _, t in hafs_rows)
    owner = [a for a, t in hafs_rows for _ in t]
    ends = [0]
    for _, t in hafs_rows:
        ends.append(ends[-1] + len(t))
    ops = SequenceMatcher(None, x, h, autojunk=False).get_opcodes()

    def to_hafs(pos):
        for tag, i1, i2, j1, j2 in ops:
            if i1 <= pos <= i2 and i2 > i1:
                if tag == "equal":
                    return j1 + pos - i1
                if pos == i1:
                    return j1
                if pos == i2:
                    return j2
                return j1 + min(pos - i1, j2 - j1)
        return len(h)

    result, start, cursor = {}, 0, 0
    for ayah, text in source_rows:
        cursor += len(text)
        end = to_hafs(cursor)
        near = min(ends, key=lambda b: abs(b - end))
        if abs(near - end) <= SNAP_LETTERS:
            end = near
        result[ayah] = sorted(set(owner[start:end]))
        start = end
    return result


def fail(message: str) -> None:
    raise SystemExit(f"VALIDATION FAILED: {message}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=Path("output/ayah_mapping/ayah_mapping.sqlite"))
    ap.add_argument("--project-root", type=Path, default=Path("."))
    args = ap.parse_args()
    db = args.db.resolve()
    if not db.is_file():
        fail(f"missing database: {db}")

    with sqlite3.connect(db) as con:
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            fail("SQLite integrity_check failed")

        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"metadata", "editions", "ayah_hafs_map"}.issubset(tables):
            fail("required tables are missing")

        source_ayahs = {}
        for edition_id, (_, folder) in EDITIONS.items():
            path = args.project_root / "input" / folder / "quran.sqlite"
            with sqlite3.connect(path) as src:
                source_ayahs[edition_id] = set(src.execute("SELECT surah, ayah FROM ayat"))
        EXPECTED = {k: (v[0], len(source_ayahs[k])) for k, v in EDITIONS.items()}

        for key, total in EXPECTED.values():
            if not key.endswith(f"-{total}"):
                fail(f"{key}: edition key does not match {total} ayahs in the source SQLite")

        editions = {
            int(row[0]): (row[1], int(row[3]))
            for row in con.execute("SELECT edition_id, edition_key, rawi, ayah_count, reference FROM editions")
        }
        if editions != {k: (v[0], v[1]) for k, v in EXPECTED.items()}:
            fail(f"unexpected editions: {editions}")

        # Every project ayah must have at least one Hafs reference.
        for edition_id, (key, _) in EXPECTED.items():
            mapped = set(con.execute(
                "SELECT DISTINCT surah, ayah FROM ayah_hafs_map WHERE edition_id=?", (edition_id,)
            ))
            if mapped != source_ayahs[edition_id]:
                fail(f"{key}: mapped ayahs differ from the source SQLite: {sorted(mapped ^ source_ayahs[edition_id])[:10]}")

            for surah in range(1, 115):
                rows = con.execute(
                    "SELECT ayah, hafs_ayah FROM ayah_hafs_map WHERE edition_id=? AND surah=? ORDER BY ayah, hafs_ayah",
                    (edition_id, surah),
                ).fetchall()
                if not rows:
                    fail(f"{key}: missing surah {surah}")
                by_ayah = {}
                for ayah, hafs_ayah in rows:
                    by_ayah.setdefault(int(ayah), []).append(int(hafs_ayah))
                last = 0
                for ayah, refs in by_ayah.items():
                    if refs != list(range(min(refs), max(refs) + 1)):
                        fail(f"{key} {surah}:{ayah}: non-contiguous Hafs refs {refs}")
                    if min(refs) < last:
                        fail(f"{key} {surah}:{ayah}: non-monotonic Hafs mapping")
                    last = max(refs)

                hafs_count = con.execute(
                    "SELECT COUNT(*) FROM ayah_hafs_map WHERE edition_id=1 AND surah=?", (surah,)
                ).fetchone()[0]
                expected_refs = set(range(2, 8)) if (edition_id != 1 and surah == 1) else set(range(1, hafs_count + 1))
                actual_refs = {int(h) for _, h in rows}
                if actual_refs != expected_refs:
                    missing = sorted(expected_refs - actual_refs)
                    extra = sorted(actual_refs - expected_refs)
                    fail(f"{key} surah {surah}: target coverage mismatch; missing={missing}, extra={extra}")

        # Every link of every non-Hafs ayah must match the boundary recomputation.
        root = args.project_root / "input"
        for edition_id, (key, folder) in EDITIONS.items():
            if edition_id == 1:
                continue
            for surah in range(1, 115):
                hafs_rows = load_ayahs(root / "hafs" / "quran.sqlite", surah)
                if surah == 1:
                    hafs_rows = hafs_rows[1:]
                wanted = refs_from_boundaries(load_ayahs(root / folder / "quran.sqlite", surah), hafs_rows)
                stored = {}
                for ayah, hafs_ayah in con.execute(
                    "SELECT ayah, hafs_ayah FROM ayah_hafs_map WHERE edition_id=? AND surah=? ORDER BY ayah, hafs_ayah",
                    (edition_id, surah),
                ):
                    stored.setdefault(ayah, []).append(hafs_ayah)
                for ayah, refs in wanted.items():
                    if stored.get(ayah) != refs:
                        fail(f"{key} {surah}:{ayah}: stored {stored.get(ayah)}, text boundaries give {refs}")

        # Hafs must be identity.
        bad = con.execute(
            "SELECT surah, ayah, hafs_ayah FROM ayah_hafs_map WHERE edition_id=1 AND (ayah != hafs_ayah) LIMIT 1"
        ).fetchone()
        if bad:
            fail(f"Hafs identity mapping broken: {bad}")

        # Critical anchors for intended semantics.
        def refs(edition_id: int, surah: int, ayah: int) -> list[int]:
            return [
                int(r[0])
                for r in con.execute(
                    "SELECT hafs_ayah FROM ayah_hafs_map WHERE edition_id=? AND surah=? AND ayah=? ORDER BY hafs_ayah",
                    (edition_id, surah, ayah),
                ).fetchall()
            ]

        # Edition IDs: Warsh=2, Qalun=3, Douri=4.
        expected_anchors = {
            (2, 1, 1): [2],      # Warsh Fatihah: الحمد... = Hafs 1:2.
            (3, 1, 1): [2],      # Qalun Fatihah.
            (4, 1, 1): [2],      # Douri Fatihah.
            (2, 1, 6): [7],      # Warsh split of Hafs Fatihah 1:7.
            (2, 1, 7): [7],
            (3, 1, 6): [7],
            (3, 1, 7): [7],
            (4, 1, 6): [7],
            (4, 1, 7): [7],
            (2, 2, 1): [1, 2],   # Al-Baqarah opening merged.
            (3, 2, 1): [1, 2],
            (4, 2, 1): [1, 2],
            (2, 16, 123): [123],
            (2, 16, 124): [124],
            (2, 16, 128): [128],
            (2, 11, 82): [82, 83],
            (2, 56, 52): [49, 50],
            (4, 2, 218): [219, 220],
            (4, 20, 88): [88, 89],
            (4, 40, 71): [71, 72],
            (4, 71, 24): [23, 24],
            (4, 67, 9): [9],    # Project Douri 6217 printed boundary.
            # Regression: one stray letter must not link the previous Hafs ayah.
            (4, 19, 1): [1, 2],
            (4, 89, 28): [25],
            (2, 19, 1): [1, 2],
            (2, 20, 25): [26],
            (2, 20, 26): [27],
            (2, 20, 27): [28],
            (2, 20, 28): [29],
            (2, 20, 29): [30],
            (2, 20, 30): [31],
            (2, 20, 31): [32],
            (2, 20, 32): [33],
            (2, 20, 86): [87, 88],
            (2, 20, 90): [91],
            (2, 20, 92): [94],
            (2, 20, 93): [95],
            (2, 20, 95): [97],
            (2, 89, 28): [25],
            (3, 19, 1): [1, 2],
            (3, 20, 25): [26],
            (3, 20, 26): [27],
            (3, 20, 27): [28],
            (3, 20, 28): [29],
            (3, 20, 29): [30],
            (3, 20, 30): [31],
            (3, 20, 31): [32],
            (3, 20, 32): [33],
            (3, 20, 86): [87, 88],
            (3, 20, 90): [91],
            (3, 20, 92): [94],
            (3, 20, 93): [95],
            (3, 20, 95): [97],
            (3, 89, 28): [25],
        }
        for key, expected_refs in expected_anchors.items():
            actual = refs(*key)
            if actual != expected_refs:
                fail(f"anchor {key}: expected {expected_refs}, got {actual}")

    print(f"VALIDATION OK: {db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
