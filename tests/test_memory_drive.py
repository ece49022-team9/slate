import concurrent.futures
import multiprocessing
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.memory.drive import (
    INDEX_FILE,
    MemoryDrive,
    MemoryEntry,
    MemoryError,
    RevisionConflictError,
    normalize_topic,
    parse_entry,
)


def _proc_worker(root_str: str, worker_id: int, count: int) -> list[str]:
    drive = MemoryDrive(Path(root_str))
    revs: list[str] = []
    for index in range(count):
        topic = "shared/notes" if index % 2 == 0 else f"worker_{worker_id}/item"
        result = drive.save_entry(
            topic,
            f"Worker {worker_id} fact number {index}",
            source=f"session:p{worker_id}-{index}",
            explicit=(index % 3 == 0),
        )
        revs.append(result["revision"])
    return revs


class MemoryDriveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "memory"
        self.drive = MemoryDrive(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_initializes_clean_git_repo_and_valid_index(self) -> None:
        self.assertTrue((self.root / ".git").is_dir())
        self.assertTrue((self.root / INDEX_FILE).is_file())
        self.assertEqual(len(self.drive.revision()), 40)
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_save_read_search_and_delete_note(self) -> None:
        saved = self.drive.save_entry(
            "preferences/coffee",
            "Prefers oat milk lattes with no sugar",
            source="session:s1",
            explicit=True,
            pin_to_index=True,
        )
        self.assertEqual(saved["topic"], "preferences/coffee")
        note = self.drive.read_note("preferences/coffee")
        self.assertEqual(len(note["entries"]), 1)
        self.assertTrue(note["entries"][0]["explicit"])
        self.assertEqual(note["entries"][0]["source"], "session:s1")
        self.assertEqual(note["reads"], 1)

        index_text = self.drive.read_index()
        self.assertIn("[[preferences/coffee]]", index_text)
        self.assertIn("Prefers oat milk lattes with no sugar", index_text)

        hits = self.drive.search("oat milk coffee")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["topic"], "preferences/coffee")

        self.drive.delete_note("preferences/coffee")
        self.assertNotIn("[[preferences/coffee]]", self.drive.read_index())
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_rejects_stale_revision(self) -> None:
        rev0 = self.drive.revision()
        self.drive.save_entry(
            "places/home",
            "Lives in West Lafayette",
            source="session:s1",
            expected_revision=rev0,
        )
        with self.assertRaises(RevisionConflictError) as ctx:
            self.drive.save_entry(
                "places/home",
                "Lives in Chicago",
                source="session:s2",
                expected_revision=rev0,
            )
        self.assertEqual(ctx.exception.status, 409)
        note = self.drive.read_note("places/home", record_usage=False)
        self.assertEqual(
            [e["text"] for e in note["entries"]], ["Lives in West Lafayette"]
        )

    def test_rejects_unsafe_paths_and_index_delete(self) -> None:
        for bad in ("", "../escape", "/etc/passwd", ".git/config", ".slate/usage"):
            with self.assertRaises(MemoryError):
                normalize_topic(bad)
        with self.assertRaises(MemoryError):
            self.drive.delete_note("MEMORY.md")

    def test_hermes_migration_is_idempotent(self) -> None:
        hermes_mem = Path(self.temp.name) / "hermes-memories"
        hermes_mem.mkdir()
        (hermes_mem / "USER.md").write_text(
            "Name is Sudarshan\n§\nPrefers concise answers", encoding="utf-8"
        )
        (hermes_mem / "MEMORY.md").write_text(
            "Uses uv for Python packages\n§\nHardware board is ESP32-S3",
            encoding="utf-8",
        )
        first = self.drive.migrate_hermes_files(hermes_mem)
        self.assertEqual(first["imported"], 4)
        second = self.drive.migrate_hermes_files(hermes_mem)
        self.assertEqual(second["imported"], 0)
        user_note = self.drive.read_note("preferences/user", record_usage=False)
        self.assertEqual(len(user_note["entries"]), 2)
        self.assertTrue(all(e["explicit"] for e in user_note["entries"]))
        self.assertTrue(
            all(e["source"] == "migrated:USER.md" for e in user_note["entries"])
        )
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_concurrent_thread_writes_never_lose_data(self) -> None:
        def write_one(index: int) -> None:
            self.drive.save_entry(
                "shared/preferences" if index % 2 == 0 else f"topics/t{index % 4}",
                f"Unique concurrent preference {index}",
                source=f"session:t{index}",
                explicit=True,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(write_one, range(24)))

        all_texts: set[str] = set()
        for item in self.drive.list_notes():
            if item["is_index"]:
                continue
            note = self.drive.read_note(item["topic"], record_usage=False)
            all_texts.update(e["text"] for e in note["entries"])
        for index in range(24):
            self.assertIn(f"Unique concurrent preference {index}", all_texts)
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_concurrent_process_writes_never_lose_data(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=4, mp_context=ctx
        ) as pool:
            futures = [
                pool.submit(_proc_worker, str(self.root), worker_id, 5)
                for worker_id in range(4)
            ]
            for future in futures:
                future.result()

        all_texts: set[str] = set()
        for item in self.drive.list_notes():
            if item["is_index"]:
                continue
            note = self.drive.read_note(item["topic"], record_usage=False)
            all_texts.update(e["text"] for e in note["entries"])
        for worker_id in range(4):
            for index in range(5):
                self.assertIn(f"Worker {worker_id} fact number {index}", all_texts)
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_entry_round_trip(self) -> None:
        entry = MemoryEntry(
            text="Bike lock code is 4821",
            source="session:s1, session:s2",
            added="2026-12-01",
            explicit=True,
        )
        parsed = parse_entry(entry.format())
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.text, entry.text)
        self.assertEqual(parsed.source, entry.source)
        self.assertEqual(parsed.added, entry.added)
        self.assertTrue(parsed.explicit)


@st.composite
def _memory_ops(draw: st.DrawFn) -> list[tuple[str, str, str]]:
    topics = [
        "people/alice",
        "people/bob",
        "places/home",
        "preferences/coffee",
        "decisions/db",
    ]
    count = draw(st.integers(min_value=1, max_value=12))
    ops: list[tuple[str, str, str]] = []
    for index in range(count):
        kind = draw(
            st.sampled_from(["save", "save", "write", "delete_note", "delete_entry"])
        )
        topic = draw(st.sampled_from(topics))
        text = (
            f"Fact {index} "
            + draw(
                st.text(
                    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ",
                    min_size=3,
                    max_size=24,
                )
            ).strip()
        )
        ops.append((kind, topic, text or f"Fact {index}"))
    return ops


class MemoryDrivePropertyTests(unittest.TestCase):
    @settings(max_examples=20, deadline=None)
    @given(ops=_memory_ops())
    def test_index_always_links_existing_notes_only(
        self, ops: list[tuple[str, str, str]]
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            drive = MemoryDrive(Path(tmp) / "mem")
            for kind, topic, text in ops:
                if kind == "save":
                    drive.save_entry(topic, text, source="session:pbt", explicit=True)
                elif kind == "write":
                    drive.write_note(
                        topic, f"# Custom\n\n- {text} [source: session:pbt]\n"
                    )
                elif kind == "delete_note":
                    try:
                        drive.delete_note(topic)
                    except MemoryError:
                        pass
                elif kind == "delete_entry":
                    try:
                        drive.delete_entry(topic, text[:6])
                    except MemoryError:
                        pass
                ok, issues = drive.verify_index_integrity()
                self.assertTrue(ok, issues)


if __name__ == "__main__":
    unittest.main()
