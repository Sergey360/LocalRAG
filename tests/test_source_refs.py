"""Pure source formatting checks; no app, ASGI host, corpus, or ML imports."""
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from localrag.services.sources import CorpusStore, corpus_relative_path, relative_source, source_refs


class SourceRefTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="source-ref-fixture-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "corpus"
        self.root.mkdir()

    def document(self, *, content="Fixture excerpt", **metadata):
        return SimpleNamespace(page_content=content, metadata={
            "source": str(self.root / "fixture.pdf"), "page": 0,
            "line_start": 3, "line_end": 6, **metadata})

    def test_corpus_view_checks_repeated_paths_once_per_scan_and_rechecks_vector_hits(self):
        source = str(self.root / "fixture.pdf")
        unsafe = "../fixture.pdf"
        docs = {str(i): self.document(source=source if i % 2 == 0 else unsafe) for i in range(12)}
        mapping = {i: doc_id for i, doc_id in enumerate(docs)}
        hits = [(docs["0"], 0.1), (docs["1"], 0.2)]
        store = SimpleNamespace(index_to_docstore_id=mapping, docstore=SimpleNamespace(search=docs.get),
                                similarity_search_with_score=lambda question, k: hits[:k])
        with patch("localrag.services.sources.corpus_relative_path", wraps=corpus_relative_path) as check:
            view = CorpusStore(store, self.root)
            self.assertEqual(list(view.index_to_docstore_id), list(range(0, 12, 2)))
            self.assertEqual(list(view.docstore._dict.values()), list(docs.values())[::2])
            self.assertEqual(check.call_count, 2)
        self.assertEqual(view.similarity_search_with_score("question", 2), hits[:1])
        with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
            self.assertEqual(view.similarity_search_with_score("question", 2), [])
            self.assertEqual(CorpusStore(store, self.root).index_to_docstore_id, {})

    def test_corpus_window_counts_slots_but_keeps_distinct_lexical_ids(self):
        first = self.document(source="first.txt")
        last = self.document(source="last.txt")
        rejected = self.document(source="../outside.txt")
        docs = {"bad": rejected, "a": first, "b": last}
        mapping = {0: "bad", 1: "a", 2: "a", 3: "b", 4: "bad"}
        hits = [(rejected, 0.1), (last, 0.2)]
        store = SimpleNamespace(index_to_docstore_id=mapping.copy(), docstore=SimpleNamespace(search=docs.get),
                                similarity_search_with_score=lambda question, k: hits[:k])
        for limit in (0, 1, 2, 10):
            with self.subTest(limit=limit), patch(
                    "localrag.services.sources.corpus_relative_path", wraps=corpus_relative_path) as check:
                view = CorpusStore(store, self.root, lexical_limit=limit)
                self.assertEqual(view.permitted_count, 3)
                self.assertEqual(list(view.index_to_docstore_id.items()), [(1, "a"), (3, "b")][:limit])
                self.assertEqual(list(view.docstore._dict.values()), [first, last][:limit])
                self.assertEqual(check.call_count, 3)
                self.assertEqual(view.similarity_search_with_score("query", 2), hits[1:])
                self.assertEqual(check.call_count, 5)
        self.assertEqual(store.index_to_docstore_id, mapping)
        self.assertIs(store.docstore.search("bad"), rejected)

    def test_named_files_share_the_lexical_window_and_keep_one_passage_each(self):
        docs = {
            "other": self.document(source="other.txt"),
            "north": self.document(source="north/schedule.txt"),
            "extra": self.document(source="north/schedule.txt", content="More"),
            "header": self.document(source="south/schedule.txt", synthetic_source_header=True),
            "south": self.document(source="south/schedule.txt"),
            "outside": self.document(source="../schedule.txt"),
        }
        store = SimpleNamespace(index_to_docstore_id=dict(enumerate(docs)), docstore=SimpleNamespace(search=docs.get))
        for limit, name, expected in ((2, "schedule.txt", ["north", "south"]),
                                      (1, "south/schedule.txt", ["south"]),
                                      (1, "missing.txt", ["other"]),
                                      (0, "south/schedule.txt", [])):
            with self.subTest(limit=limit, name=name):
                view = CorpusStore(store, self.root, lexical_limit=limit, preferred_files={name})
                self.assertEqual(view.permitted_count, 5)
                self.assertEqual(list(view.index_to_docstore_id.values()), expected)
                self.assertEqual(list(view.docstore._dict), expected)

    def test_empty_lexical_window_does_not_skip_filtering_the_last_source(self):
        docs = {"a": self.document(), "b": self.document(source="../outside.txt")}
        store = SimpleNamespace(index_to_docstore_id={0: "a", 1: "b"}, docstore=SimpleNamespace(search=docs.get))
        view = CorpusStore(store, self.root, lexical_limit=0)
        self.assertEqual(view.permitted_count, 1)
        self.assertFalse(view.index_to_docstore_id)
        self.assertIsNone(view.docstore.search("a"))
        with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
            self.assertEqual(CorpusStore(store, self.root, lexical_limit=0).permitted_count, 0)

    def test_oversized_integer_scores_are_omitted_without_losing_source(self):
        for score in (10**400, -(10**400), 10**1000, -(10**1000)):
            with self.subTest(negative=score < 0, digits=len(str(abs(score)))):
                sources = source_refs([self.document()], [{"score": score}], self.root)
                self.assertEqual(len(sources), 1)
                self.assertIsNone(sources[0].score)
                self.assertIsNone(sources[0].score_kind)
                self.assertEqual((sources[0].file, sources[0].page, sources[0].line_start,
                                  sources[0].line_end, sources[0].excerpt),
                                 ("fixture.pdf", 1, 3, 6, "Fixture excerpt"))
                json.dumps(sources[0].model_dump(), allow_nan=False)

    def test_nonfinite_scores_are_omitted(self):
        for score in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(score=score):
                source, = source_refs([self.document()], [{"score": score}], self.root)
                self.assertIsNone(source.score)
                self.assertIsNone(source.score_kind)
                json.dumps(source.model_dump(), allow_nan=False)

    def test_finite_scores_preserve_unbounded_ranking_values(self):
        for score in (0, -1, 1.125, 1e300, -1e300, 10**300, 1e-300):
            with self.subTest(score=score):
                source, = source_refs([self.document()], [{"score": score}], self.root)
                self.assertEqual(source.score, float(score))
                self.assertEqual(source.score_kind, "hybrid_rank")
                json.dumps(source.model_dump(), allow_nan=False)

    def test_nonnumeric_and_boolean_scores_remain_absent(self):
        for score in (None, True, False, "1.25", {}, []):
            with self.subTest(score=score):
                source, = source_refs([self.document()], [{"score": score}], self.root)
                self.assertIsNone(source.score)
                self.assertIsNone(source.score_kind)
        for debug_rows in ([], [{}]):
            source, = source_refs([self.document()], debug_rows, self.root)
            self.assertIsNone(source.score)

    def test_metadata_and_synthetic_excerpt_semantics_are_preserved(self):
        document = self.document(content="x" * 2100, synthetic_source_header=True)
        source, = source_refs([document], [{"score": 3.25}], self.root)
        self.assertEqual(source.file, "fixture.pdf")
        self.assertTrue(source.synthetic)
        self.assertEqual((source.page, source.line_start, source.line_end), (None, None, None))
        self.assertEqual(source.excerpt, "x" * 2000)
        self.assertEqual(source.score, 3.25)

    def test_outside_sources_stay_excluded_and_scores_keep_original_rank(self):
        documents = [self.document(), self.document(source="../outside.txt"),
                     self.document(source="nested/fixture.txt", page=None)]
        sources = source_refs(documents, [{"score": 4.25}, {"score": 999}, {"score": -2.5}], self.root)
        self.assertEqual([source.file for source in sources], ["fixture.pdf", "nested/fixture.txt"])
        self.assertEqual([source.score for source in sources], [4.25, -2.5])
        self.assertEqual([source.page for source in sources], [1, None])

    def test_parent_components_are_rejected_even_when_they_resolve_back_inside(self):
        for path in ("section/../fixture.pdf", self.root / "section" / ".." / "fixture.pdf"):
            with self.subTest(path=path):
                self.assertIsNone(relative_source(self.document(source=path), self.root))

    def test_links_are_excluded_even_when_the_target_is_inside(self):
        target = self.root / "fixture.pdf"
        target.touch()
        link = self.root / "alias.pdf"
        try:
            link.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows does not grant symlink creation")
            raise
        self.assertIsNone(relative_source(self.document(source=link), self.root))
        self.assertEqual(relative_source(self.document(source=target), self.root), "fixture.pdf")

    def test_foreign_windows_paths_do_not_trigger_filesystem_lookup(self):
        with patch.object(Path, "resolve", side_effect=AssertionError("Resolved a foreign path")), \
             patch.object(Path, "lstat", side_effect=AssertionError("Read a foreign path")):
            for path in (r"\\example.invalid\share\notes.txt", "Z:relative.txt", r"\rooted.txt",
                         "C:/outside-corpus/notes.txt", r"..\outside.txt"):
                with self.subTest(path=path):
                    self.assertIsNone(relative_source(self.document(source=path), self.root))

    def test_redirected_parent_is_rejected_before_visiting_children(self):
        parent = self.root / "redirect"
        original = Path.lstat

        def metadata(path):
            if path == parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            if parent in path.parents:
                self.fail("Looked up a child of a redirected directory")
            return original(path)

        with patch.object(Path, "lstat", metadata):
            self.assertIsNone(relative_source(self.document(source=parent / "notes.txt"), self.root))
        with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
            self.assertIsNone(relative_source(self.document(), self.root))

    def test_one_unrepresentable_score_does_not_discard_other_rows(self):
        documents = [self.document(source="one.txt"), self.document(source="two.txt")]
        sources = source_refs(documents, [{"score": 10**1000}, {"score": 2.25}], self.root)
        self.assertEqual([source.file for source in sources], ["one.txt", "two.txt"])
        self.assertEqual([source.score for source in sources], [None, 2.25])
        self.assertEqual([source.score_kind for source in sources], [None, "hybrid_rank"])


if __name__ == "__main__":
    unittest.main()
