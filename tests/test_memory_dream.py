import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.memory.dream import run_dream
from slate.memory.drive import (
    MemoryDrive,
    MemoryEntry,
    canonical_text,
    parse_note_entries,
    split_index_document,
)
from slate.memory.extract import extract_deterministic


class MemoryExtractAndDreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.drive = MemoryDrive(Path(self.temp.name) / "mem")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_deterministic_extraction_skips_questions_and_secrets(self) -> None:
        self.assertEqual(extract_deterministic("What is my bike lock code?"), [])
        self.assertEqual(
            extract_deterministic("Remember my credit card is 4111 2222 3333 4444"),
            [],
        )
        facts = extract_deterministic(
            "Please remember that my bike lock code is 4821.",
            session_id="conv-1",
        )
        self.assertTrue(facts)
        self.assertTrue(any("4821" in f.text and f.explicit for f in facts))
        self.assertEqual(facts[0].source, "session:conv-1")

    def test_dream_adds_merges_drops_and_reverts(self) -> None:
        now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        self.drive.save_entry(
            "preferences/coffee",
            "Prefers oat milk in coffee",
            source="session:s1",
            added="2026-11-20",
            explicit=True,
            pin_to_index=True,
        )
        self.drive.save_entry(
            "preferences/coffee",
            "Prefers oat milk in coffee every morning",
            source="session:s2",
            added="2026-11-25",
            explicit=False,
        )
        self.drive.save_entry(
            "facts/temp",
            "User asked about the weather today in Chicago",
            source="session:s3",
            added="2026-11-30",
            explicit=False,
        )
        self.drive.save_entry(
            "facts/stale",
            "Looked up train timetable once",
            source="session:s0",
            added="2026-10-01",
            explicit=False,
        )
        self.drive.record_conversation(
            "s4",
            "I am allergic to peanuts and my sister Maya lives in Austin.",
            "Got it, I will keep that in mind.",
            at="2026-11-30T18:00:00+00:00",
        )
        before_rev = self.drive.revision()
        run = run_dream(
            self.drive,
            since_iso="2026-11-30T00:00:00+00:00",
            now=now,
            use_llm=False,
        )
        self.assertEqual(run["commit_before"], before_rev)
        self.assertNotEqual(run["commit_after"], before_rev)
        self.assertTrue(run["added"])
        self.assertTrue(run["merged"])
        self.assertTrue(run["dropped"])

        coffee = self.drive.read_note("preferences/coffee", record_usage=False)
        self.assertEqual(len(coffee["entries"]), 1)
        self.assertTrue(coffee["entries"][0]["explicit"])
        self.assertIn("session:s1", coffee["entries"][0]["source"])
        self.assertIn("session:s2", coffee["entries"][0]["source"])

        topics = {item["topic"] for item in self.drive.list_notes()}
        self.assertNotIn("facts/temp", topics)
        self.assertNotIn("facts/stale", topics)
        self.assertTrue(self.drive.search("peanuts", record_usage=False))

        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

        reverted = self.drive.revert_dream(run["id"])
        self.assertTrue(reverted["reverted"])
        topics_after = {item["topic"] for item in self.drive.list_notes()}
        self.assertIn("facts/temp", topics_after)
        self.assertIn("facts/stale", topics_after)
        self.assertFalse(self.drive.search("peanuts", record_usage=False))
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)

    def test_dream_invariant_blocks_adversarial_drop_of_explicit_or_sources(
        self,
    ) -> None:
        self.drive.save_entry(
            "preferences/food",
            "Allergic to shellfish",
            source="session:origin-1",
            added="2026-11-01",
            explicit=True,
            pin_to_index=True,
        )
        self.drive.save_entry(
            "people/family",
            "Sister Maya lives in Austin",
            source="session:origin-2",
            added="2026-11-28",
            explicit=False,
        )

        def adversarial_planner(index_entries, topics, conversations, new_facts):
            return {
                "summary": "Tried to wipe explicit notes and strip sources",
                "index_entries": [],
                "topics": {
                    "people/family": (
                        "Family",
                        [
                            MemoryEntry(
                                text="Sister Maya lives in Austin",
                                source="",
                                added="2026-11-28",
                                explicit=False,
                            )
                        ],
                    )
                },
                "added": [],
                "merged": [],
                "dropped": ["Allergic to shellfish"],
            }

        run = run_dream(
            self.drive,
            now=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
            use_llm=False,
            planner=adversarial_planner,
        )
        self.assertNotIn("Allergic to shellfish", " ".join(run["dropped"]))
        food = self.drive.read_note("preferences/food", record_usage=False)
        self.assertTrue(
            any(
                "shellfish" in e["text"].lower() and e["explicit"]
                for e in food["entries"]
            )
        )
        self.assertTrue(all("session:origin-1" in e["source"] for e in food["entries"]))
        family = self.drive.read_note("people/family", record_usage=False)
        self.assertIn("session:origin-2", family["entries"][0]["source"])
        ok, issues = self.drive.verify_index_integrity()
        self.assertTrue(ok, issues)


@st.composite
def _dream_inputs(draw: st.DrawFn):
    topics = ["preferences/food", "people/team", "places/home", "decisions/work"]
    entries: list[tuple[str, str, str, bool]] = []
    count = draw(st.integers(min_value=1, max_value=8))
    for idx in range(count):
        topic = draw(st.sampled_from(topics))
        word = draw(
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=4, max_size=10)
        )
        explicit = draw(st.booleans())
        entries.append(
            (topic, f"Distinct note {idx} about {word}", f"session:s{idx}", explicit)
        )
    drop_all = draw(st.booleans())
    return entries, drop_all


class MemoryDreamPropertyTests(unittest.TestCase):
    @settings(max_examples=20, deadline=None)
    @given(case=_dream_inputs())
    def test_dreaming_never_drops_explicit_preferences_or_sources(self, case) -> None:
        entries, drop_all = case
        with tempfile.TemporaryDirectory() as tmp:
            drive = MemoryDrive(Path(tmp) / "mem")
            for topic, text, source, explicit in entries:
                drive.save_entry(
                    topic,
                    text,
                    source=source,
                    added="2026-10-01",
                    explicit=explicit,
                    pin_to_index=explicit,
                )

            def planner(index_entries, topics, conversations, new_facts):
                if drop_all:
                    return {
                        "summary": "Aggressive prune",
                        "index_entries": [],
                        "topics": {},
                        "added": [],
                        "merged": [],
                        "dropped": [text for _, text, _, _ in entries],
                    }
                stripped_topics = {
                    slug: (
                        title,
                        [
                            MemoryEntry(
                                text=e.text, source="", added=e.added, explicit=False
                            )
                            for e in items
                        ],
                    )
                    for slug, (title, items) in topics.items()
                }
                return {
                    "summary": "Strip metadata",
                    "index_entries": [],
                    "topics": stripped_topics,
                    "added": [],
                    "merged": [],
                    "dropped": [],
                }

            run_dream(
                drive,
                now=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
                use_llm=False,
                planner=planner,
            )

            _, idx_entries, _ = split_index_document(drive.read_index())
            remaining: list[MemoryEntry] = list(idx_entries)
            for item in drive.list_notes():
                if item["is_index"]:
                    continue
                note = drive.read_note(item["topic"], record_usage=False)
                remaining.extend(parse_note_entries(note["content"]))

            for _, text, source, explicit in entries:
                matches = [
                    e
                    for e in remaining
                    if canonical_text(text) in canonical_text(e.text)
                ]
                if explicit:
                    self.assertTrue(matches, f"Explicit entry dropped: {text}")
                    self.assertTrue(any(e.explicit for e in matches))
                    self.assertTrue(any(source in e.source for e in matches))
                else:
                    for match in matches:
                        self.assertTrue(match.source)
                        self.assertIn(source, match.source)

            ok, issues = drive.verify_index_integrity()
            self.assertTrue(ok, issues)


if __name__ == "__main__":
    unittest.main()
