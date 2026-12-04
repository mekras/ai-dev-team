"""Проверки средств корпуса знаний: указатели и адреса источников."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

import yaml

TOOLS = Path(__file__).resolve().parent


def load(script_name: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, TOOLS / script_name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


index_check = load("check-knowledge-index.py", "check_knowledge_index")
sources = load("check-knowledge-sources.py", "check_knowledge_sources")
source_index = load("check-knowledge-source-index.py", "check_knowledge_source_index")
fetch_queue = load("fetch-knowledge-queue.py", "fetch_knowledge_queue")
transcribe_queue = load("transcribe-knowledge-queue.py", "transcribe_knowledge_queue")


def make_corpus(root: Path) -> Path:
    knowledge = root / "knowledge"
    unit = knowledge / "data" / "demo" / "items" / "intro"
    unit.mkdir(parents=True)
    (knowledge / "index").mkdir()
    (knowledge / "corpus.yml").write_text("contract_version: 2\n", encoding="utf-8")

    (knowledge / "data" / "demo" / "source.yml").write_text(
        yaml.safe_dump(
            {
                "id": "DEMO",
                "slug": "demo",
                "url": "https://example.test/page",
                "locator": "local:DEMO",
                "last_checked_at": "2026-01-01",
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (knowledge / "index" / "items.yml").write_text("items: []\n", encoding="utf-8")
    (knowledge / "index" / "statements.yml").write_text(
        "statements: []\n", encoding="utf-8"
    )
    return knowledge


class IndexCheckTest(unittest.TestCase):
    """Обёртка над переносимой пересборкой указателей."""

    def setUp(self) -> None:
        self.original_rebuild = index_check.rebuild

    def tearDown(self) -> None:
        index_check.rebuild = self.original_rebuild

    def fake_rebuild(self, effect=None):
        def rebuild(corpus_root: Path):
            if effect is not None:
                effect(corpus_root)
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")

        return rebuild

    def test_no_drift_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            index_check.rebuild = self.fake_rebuild()

            self.assertEqual(index_check.main(["--corpus-root", str(knowledge)]), 0)

    def test_drift_is_reported_and_tree_is_left_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            target = knowledge / "index" / "statements.yml"

            def overwrite(corpus_root: Path) -> None:
                target.write_text("statements: [{id: DEMO-001}]\n", encoding="utf-8")

            index_check.rebuild = self.fake_rebuild(overwrite)

            self.assertEqual(index_check.main(["--corpus-root", str(knowledge)]), 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "statements: []\n")

    def test_write_keeps_rebuilt_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            target = knowledge / "index" / "statements.yml"

            def overwrite(corpus_root: Path) -> None:
                target.write_text("statements: [{id: DEMO-001}]\n", encoding="utf-8")

            index_check.rebuild = self.fake_rebuild(overwrite)

            argv = ["--corpus-root", str(knowledge), "--write"]
            self.assertEqual(index_check.main(argv), 0)
            self.assertIn("DEMO-001", target.read_text(encoding="utf-8"))

    def test_missing_index_file_counts_as_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            (knowledge / "index" / "items.yml").unlink()

            def create(corpus_root: Path) -> None:
                (knowledge / "index" / "items.yml").write_text(
                    "items: []\n", encoding="utf-8"
                )

            index_check.rebuild = self.fake_rebuild(create)

            self.assertEqual(index_check.main(["--corpus-root", str(knowledge)]), 1)
            self.assertFalse((knowledge / "index" / "items.yml").exists())

    def test_failed_rebuild_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))

            def failing(corpus_root: Path):
                return subprocess.CompletedProcess([], 1, stdout="", stderr="сбой")

            index_check.rebuild = failing

            self.assertEqual(index_check.main(["--corpus-root", str(knowledge)]), 2)

    def test_missing_corpus_contract_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(index_check.main(["--corpus-root", tmp]), 2)

    def test_rebuild_runs_from_project_root(self) -> None:
        """Контроллеру нужен доступ к решениям за пределами корпуса."""
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            seen: dict[str, object] = {}

            def capture(command, **kwargs):
                seen["command"] = command
                seen.update(kwargs)
                return subprocess.CompletedProcess([], 0, stdout="", stderr="")

            original_run = subprocess.run
            subprocess.run = capture
            try:
                self.original_rebuild(knowledge)
            finally:
                subprocess.run = original_run

            self.assertEqual(seen.get("cwd"), knowledge.parent)
            self.assertEqual(seen["command"][2:4], ["knowledge", "--rebuild-indexes"])

    def test_generated_statement_paths_remain_corpus_relative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            index = knowledge / "index" / "statements.yml"
            index.write_text(
                "statements:\n- id: DEMO-001\n"
                "  path: knowledge/data/demo/items/intro/statements.yml\n",
                encoding="utf-8",
            )

            index_check.normalize_statement_paths(index, "knowledge")

            self.assertIn(
                "  path: data/demo/items/intro/statements.yml\n",
                index.read_text(encoding="utf-8"),
            )


class SourceCheckTest(unittest.TestCase):
    def test_collects_only_network_addresses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            targets, skipped = sources.collect_targets(knowledge / "data")

            self.assertEqual([t.url for t in targets], ["https://example.test/page"])
            self.assertEqual(skipped, [])

    def test_source_without_network_address_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))
            card = knowledge / "data" / "demo" / "source.yml"
            card.write_text(
                yaml.safe_dump(
                    {"id": "DEMO", "slug": "demo", "locator": "local:DEMO"},
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )

            targets, skipped = sources.collect_targets(knowledge / "data")

            self.assertEqual(targets, [])
            self.assertEqual(len(skipped), 1)
            self.assertIn("DEMO", skipped[0])

    def test_stale_source_is_detected(self) -> None:
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp:
            knowledge = make_corpus(Path(tmp))

            fresh = sources.stale_sources(knowledge / "data", date(2026, 1, 2))
            stale = sources.stale_sources(knowledge / "data", date(2027, 1, 1))

            self.assertEqual(fresh, [])
            self.assertEqual(len(stale), 1)


def make_queue_source(root: Path, stage: str) -> tuple[Path, Path]:
    source = root / "source.yml"
    unit = root / "items" / "unit"
    unit.mkdir(parents=True)
    source.write_text(yaml.safe_dump({"id": "DEMO", "copy_policy": "fragments_only"}))
    (root / "items.yml").write_text(yaml.safe_dump({"items": [
        {"id": "DEMO-unit", "path": "items/unit", "workflow_stage": stage}
    ]}))
    (unit / "item.yml").write_text(yaml.safe_dump({
        "id": "DEMO-unit", "workflow_stage": stage,
        "fetch_url": "https://example.test/fragment"
    }))
    return source, unit


class FetchQueueTest(unittest.TestCase):
    def test_fetches_indexed_unit_and_repeat_is_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, unit = make_queue_source(Path(tmp), "needs_fetch")
            original_source = source.read_bytes()

            def download(url, destination):
                self.assertEqual(url, "https://example.test/fragment")
                destination.write_text("selected fragment", encoding="utf-8")
            with patch.object(fetch_queue, "download_fragment", side_effect=download) as call:
                self.assertEqual(fetch_queue.fetch_source(source), 1)
                self.assertEqual(fetch_queue.fetch_source(source), 0)
                self.assertEqual(call.call_count, 1)
            self.assertEqual((unit / "fragment.html").read_text(), "selected fragment")
            unit_card = yaml.safe_load((unit / "item.yml").read_text())
            self.assertEqual(unit_card["workflow_stage"], "fetched")
            item_index = yaml.safe_load((source.parent / "items.yml").read_text())
            self.assertEqual(item_index["items"][0]["workflow_stage"], "fetched")
            self.assertEqual(source.read_bytes(), original_source)

    def test_accepts_only_selected_items(self) -> None:
        self.assertTrue(fetch_queue.eligible({"workflow_stage": "needs_fetch"}))
        self.assertTrue(
            fetch_queue.eligible(
                {
                    "workflow_stage": "indexed",
                    "processing_scope": "selected_fragments",
                }
            )
        )
        self.assertFalse(fetch_queue.eligible({"workflow_stage": "indexed"}))

    def test_rejects_path_outside_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source_dir = Path(tmp) / "source"
            source_dir.mkdir()
            with self.assertRaises(ValueError):
                fetch_queue.item_directory(source_dir, {"path": "../../outside"})


class TranscribeQueueTest(unittest.TestCase):
    def test_transcribes_indexed_unit_and_repeat_is_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, unit = make_queue_source(Path(tmp), "needs_transcript")
            original_source = source.read_bytes()
            (unit / "audio.tmp.wav").write_bytes(b"audio fixture")
            def run(argv, **kwargs):
                if argv[0] == "fixture-whisper":
                    (unit / "audio.tmp.txt").write_text("raw transcript", encoding="utf-8")
                else:
                    self.assertEqual((unit / "transcript.txt").read_text(), "raw transcript")
                return subprocess.CompletedProcess(argv, 0)
            with patch.object(transcribe_queue.subprocess, "run", side_effect=run) as call:
                self.assertEqual(
                    transcribe_queue.transcribe(source, "fixture-whisper", Path("validator.py")), 1
                )
                self.assertEqual(
                    transcribe_queue.transcribe(source, "fixture-whisper", Path("validator.py")), 0
                )
                self.assertEqual(call.call_count, 2)
            self.assertEqual((unit / "transcript.txt").read_text(), "raw transcript")
            unit_card = yaml.safe_load((unit / "item.yml").read_text())
            self.assertEqual(unit_card["workflow_stage"], "raw_transcribed")
            item_index = yaml.safe_load((source.parent / "items.yml").read_text())
            self.assertEqual(item_index["items"][0]["workflow_stage"], "raw_transcribed")
            self.assertEqual(source.read_bytes(), original_source)

    def test_rejects_path_outside_source_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, unit = make_queue_source(Path(tmp), "needs_transcript")
            (source.parent / "items.yml").write_text(yaml.safe_dump({"items": [
                {"path": "../../outside", "workflow_stage": "needs_transcript"}
            ]}))
            with patch.object(transcribe_queue.subprocess, "run") as call:
                with self.assertRaises(ValueError):
                    transcribe_queue.transcribe(source, "whisper", Path("validator.py"))
                call.assert_not_called()

    def test_failed_validation_leaves_unit_queued_for_safe_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, unit = make_queue_source(Path(tmp), "needs_transcript")
            (unit / "transcript.txt").write_text("saved transcript", encoding="utf-8")
            with patch.object(transcribe_queue.subprocess, "run", side_effect=
                subprocess.CalledProcessError(1, ["validator"])):
                with self.assertRaises(subprocess.CalledProcessError):
                    transcribe_queue.transcribe(source, "whisper", Path("validator.py"))
            unit_card = yaml.safe_load((unit / "item.yml").read_text())
            self.assertEqual(unit_card["workflow_stage"], "needs_transcript")
            self.assertEqual((unit / "transcript.txt").read_text(), "saved transcript")
            with patch.object(transcribe_queue.subprocess, "run", return_value=
                subprocess.CompletedProcess([], 0)) as call:
                self.assertEqual(
                    transcribe_queue.transcribe(source, "whisper", Path("validator.py")), 0
                )
                self.assertEqual(call.call_count, 1)
                self.assertEqual(call.call_args.args[0][0], "python3")
            unit_card = yaml.safe_load((unit / "item.yml").read_text())
            self.assertEqual(unit_card["workflow_stage"], "raw_transcribed")

    def test_selects_the_only_media_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            media = directory / "recording.tmp.mp3"
            media.write_bytes(b"audio")

            self.assertEqual(transcribe_queue.media_file(directory), media)

    def test_rejects_ambiguous_media_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "first.tmp.mp3").write_bytes(b"audio")
            (directory / "second.tmp.wav").write_bytes(b"audio")

            self.assertIsNone(transcribe_queue.media_file(directory))


class SourceIndexTest(unittest.TestCase):
    def test_augment_revision_requires_complete_article_metadata_at_exact_url(self) -> None:
        url = source_index.AUGMENT_GUIDE
        article = {
            "@type": "BlogPosting",
            "mainEntityOfPage": {"@id": url},
            "dateModified": "2026-06-18T18:04:40Z",
        }
        open_script = b'<script type="application/ld+json">'
        with patch.object(source_index, "build_opener") as factory:
            response = factory.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = Message()
            response.headers["Content-Type"] = "text/html"
            response.headers["Content-Encoding"] = "gzip"
            complete = open_script + json.dumps(article).encode() + b"</script>"
            response.read1.side_effect = io.BytesIO(gzip.compress(complete)).read1
            self.assertEqual(source_index.augment_article_revision(url), (
                "augment-article-modified", "2026-06-18T18:04:40+00:00",
            ))
            article["mainEntityOfPage"]["@id"] = url + "-other"
            other = open_script + json.dumps(article).encode() + b"</script>"
            for body in (complete.removesuffix(b"</script>"), other):
                with self.subTest(body=body):
                    response.read1.side_effect = io.BytesIO(gzip.compress(body)).read1
                    self.assertIsNone(source_index.augment_article_revision(url))

    def test_material_uses_live_bundle_but_compares_overview_content(self) -> None:
        url = source_index.MATERIAL_HOME
        filename = "a513b32c-174e-4b85-8553-60701c021797.json"

        def observe(bundle_name, version, text, updated="old"):
            home = f'<script src="/static/angular/main.{bundle_name}.js"></script>'
            route = {
                "slug": "", "exportedCarbonFileId": filename,
                "carbonPath": "m3/pages/material-design",
            }
            bundle = f'carbonVersion:"{version}",' + json.dumps(route, separators=(",", ":"))
            payload = {"slug": "material-design", "sections": [text], "updatedTimestamp": updated}
            with patch.object(source_index, "provider_document") as get:
                get.side_effect = [home.encode(), bundle.encode(), json.dumps(payload).encode()]
                marker = source_index.material_overview_content(url)
                self.assertEqual([call.args[0] for call in get.call_args_list], [
                    url, url + f"static/angular/main.{bundle_name}.js",
                    url + f"_dsm/content/m3/{version}/{filename}",
                ])
                return marker

        first = observe("a", "2026-11-19_06-20-01", "Overview")
        self.assertIsNotNone(first)
        self.assertEqual(first, observe("b", "2026-11-20_06-20-01", "Overview", updated="new"))
        self.assertNotEqual(first, observe("b", "2026-11-20_06-20-01", "Changed"))

    def test_provider_observation_never_falls_back_to_shell_marker(self) -> None:
        key = ("MD3", source_index.MATERIAL_HOME)
        with (
            patch.dict(source_index.PROVIDER_MARKERS, {key: lambda url: None}),
            patch.object(source_index, "target_marker") as ordinary,
        ):
            _, missing = source_index.observe({"overview": [key[1]]}, source_id=key[0])
        self.assertEqual(missing, ["overview"])
        ordinary.assert_not_called()

    def test_xem7_fingerprints_article_not_page_chrome(self) -> None:
        url = source_index.XEM7_ARTICLE
        article_id = source_index.XEM7_ARTICLE_ID
        page = (
            f'<link rel="canonical" href="{url}"/>'
            f'<script>"rest_id":"{article_id}"</script>'
            '<h1 data-article-part="title">Title</h1>'
            '<div data-article-body-html=""><p>Body</p></div>'
            '<aside>Views: 123</aside>'
        )
        with patch.object(source_index, "provider_document") as get:
            get.return_value = page.encode()
            marker = source_index.xem7_article_content(url)
            self.assertIsNotNone(marker)
            get.return_value = page.replace("123", "456").encode()
            self.assertEqual(source_index.xem7_article_content(url), marker)
            get.return_value = page.replace("Body", "Changed").encode()
            self.assertNotEqual(source_index.xem7_article_content(url), marker)
            for invalid in (
                page.replace(url, source_index.XEM7_POST),
                page.replace(article_id, "123"),
                page.replace("data-article-body-html", "data-placeholder"),
            ):
                with self.subTest(invalid=invalid):
                    get.return_value = invalid.encode()
                    self.assertIsNone(source_index.xem7_article_content(url))

    def test_explicit_document_redirect_keeps_head_on_original_https_origin(self) -> None:
        redirect = source_index.SameOriginRedirect()
        request = Request("https://example.test/download", method="HEAD")
        for target in ("https://other.test/document", "http://example.test/document"):
            self.assertIsNone(redirect.redirect_request(request, None, 302, "", {}, target))
        target = "https://example.test/document"
        result = redirect.redirect_request(request, None, 302, "", {}, target)
        self.assertEqual((result.full_url, result.get_method()), (target, "HEAD"))

    def test_pdf_range_requires_strong_marker_and_pdf_prefix(self) -> None:
        url = "https://example.test/guide.pdf"
        with patch.object(source_index, "build_opener") as factory:
            opener = factory.return_value
            response = opener.open.return_value.__enter__.return_value
            response.headers = Message()
            response.headers["Content-Type"] = "application/pdf"
            response.headers["Content-Range"] = "bytes 0-63/120"
            response.headers["ETag"] = '"pdf"'
            response.status = 206
            response.read.return_value = b"%PDF-"
            self.assertEqual(source_index.pdf_range_marker(url), ("etag", '"pdf"'))
            self.assertEqual(opener.open.call_args.args[0].get_header("Range"), "bytes=0-63")
            for status, etag, prefix in (
                (200, '"pdf"', b"%PDF-"),
                (206, 'W/"pdf"', b"%PDF-"),
                (206, '"pdf"', b"<html"),
            ):
                with self.subTest(status=status, etag=etag, prefix=prefix):
                    response.status = status
                    response.headers.replace_header("ETag", etag)
                    response.read.return_value = prefix
                    self.assertIsNone(source_index.pdf_range_marker(url))

    def test_html_content_marker_ignores_chrome_and_rejects_missing_root(self) -> None:
        url = "https://example.test/article"
        with patch.object(source_index, "build_opener") as factory:
            response = factory.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = Message()
            response.headers["Content-Type"] = "text/html; charset=utf-8"
            response.read.return_value = b"<nav>old</nav><main><p>exact</p></main>"
            marker = source_index.html_content_marker(url, "main")
            self.assertEqual(marker, ("html-content-sha256", hashlib.sha256(b"<p>exact</p>").hexdigest()))
            response.read.return_value = b"<nav>new</nav><main><p>exact</p></main>"
            self.assertEqual(source_index.html_content_marker(url, "main"), marker)
            for invalid in (b"<main>unfinished", b"<main>A</main><main>B</main>", b"<div id=main>A</div>"):
                with self.subTest(invalid=invalid):
                    response.read.return_value = invalid
                    self.assertIsNone(source_index.html_content_marker(url, "main"))

    def test_unresolved_index_unit_keeps_observation_partial(self) -> None:
        targets, unresolved = source_index.read_targets(
            {
                "index_targets": {"article": ["https://example.test/article"]},
                "index_unresolved_units": {"appendix": "Не найден адрес приложения."},
            },
            {"article", "appendix"},
        )
        with patch.object(source_index, "read_version_marker", return_value=("etag", '"a"')):
            observation, missing = source_index.observe(targets)
        result = {}
        self.assertFalse(missing)
        source_index.index_result(result, observation, list(unresolved))
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["observation"]["complete"])

    def test_unstable_http_marker_is_not_a_complete_observation(self) -> None:
        with patch.object(source_index, "read_version_marker", side_effect=[("etag", '"a"'), ("etag", '"b"')]):
            observation, missing = source_index.observe({"page": ["https://example.test/"]}, confirm=True)
        self.assertEqual(missing, ["page"])
        self.assertEqual(observation["units"], {})

    def test_html_head_reads_explicit_revision_only(self) -> None:
        parser = source_index.RevisionMetadata()
        parser.feed(
            '<head><meta property="article:published_time" content="2026-01-01">'
            '<script type="application/ld+json">{"dateModified":"2026-11-02"}</script>'
            '</head><body><meta property="article:modified_time" content="2026-11-03">'
        )
        self.assertTrue(parser.ended)
        self.assertEqual(parser.dates, {"2026-11-02T00:00:00"})

    def test_removed_git_path_does_not_use_its_historical_commit(self) -> None:
        url = "https://api.github.com/repos/example/project/commits?path=docs&per_page=1"
        with patch.object(source_index, "build_opener") as factory:
            opener = factory.return_value
            opener.open.side_effect = OSError("404")
            self.assertIsNone(source_index.git_path_marker(url))
            self.assertEqual(opener.open.call_count, 1)
            self.assertEqual(opener.open.call_args.args[0].get_method(), "HEAD")

    def test_release_marker_uses_only_the_named_asset(self) -> None:
        body = (
            '{"assets":[{"name":"other.zip","digest":"sha256:' + 'b' * 64
            + '"},{"name":"selected.zip","digest":"sha256:' + 'a' * 64 + '"}]}'
        ).encode()
        endpoint = "https://api.github.com/repos/example/project/releases/latest"
        with patch.object(source_index, "build_opener") as factory:
            response = factory.return_value.open.return_value.__enter__.return_value
            response.read.return_value = body
            self.assertEqual(source_index.github_release_marker(endpoint, "selected.zip"),
                             ("github-release-sha256", "a" * 64))
            self.assertIsNone(source_index.github_release_marker(endpoint, "absent.zip"))

    def test_local_copy_mismatch_is_not_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            corpus = make_corpus(Path(tmp))
            root = corpus / "data/demo"
            artifact = root / "items/intro/copy.local.pdf"
            expected = hashlib.sha256(b"original").hexdigest()
            artifact.write_bytes(b"other")
            observation, missing = source_index.observe_local(root, {"demo": (artifact, expected)})
            self.assertFalse(observation["complete"])
            self.assertEqual(observation["units"], {})
            self.assertIn("не совпал", missing[0])


if __name__ == "__main__":
    unittest.main()
