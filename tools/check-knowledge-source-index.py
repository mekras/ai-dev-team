#!/usr/bin/env python3
"""Сверить зарегистрированные публикации и целостность локальных копий."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml


HTTP_ADAPTER = "project.http-index"
LOCAL_ADAPTER = "project.local-index"
ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]+"')
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
METADATA_LIMIT = 32768
RELEASE_METADATA_LIMIT = 1048576
HTML_LIMIT = 2097152
ARTICLE_METADATA_LIMIT = 128 * 1024
AUGMENT_GUIDE = (
    "https://www.augmentcode.com/guides/spec-as-source-of-truth-rebuildable-codebase"
)
MATERIAL_HOME = "https://m3.material.io/"
XEM7_POST = "https://x.com/EXM7777/status/2060736517564477901"
XEM7_ARTICLE = "https://x.com/EXM7777/article/2060736517564477901"
XEM7_ARTICLE_ID = "2060729909690224640"
JSON_LD_SCRIPT = re.compile(
    rb'<script\s+type="application/ld\+json"\s*>([^<]+)</script>'
)


def public_https(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and not parts.fragment
    )


class NoRedirect(HTTPRedirectHandler):
    """Переадресованный материал нужно отдельно сопоставить с карточкой."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SameOriginRedirect(HTTPRedirectHandler):
    """Разрешает переход только внутри указанного в карточке сайта."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_https(newurl) or urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            return None
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            redirected.method = req.get_method()
        return redirected


def read_version_marker(url: str, *, same_origin_docx: bool = False) -> tuple[str, str] | None:
    request = Request(url, method="HEAD", headers={"User-Agent": "ai-dev-team-source-index/1"})
    redirect = SameOriginRedirect() if same_origin_docx else NoRedirect()
    try:
        with build_opener(redirect).open(request, timeout=8) as response:
            if response.status != 200:
                return None
            if same_origin_docx and response.headers.get_content_type() != (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ):
                return None
            etag = response.headers.get("ETag", "")
            if ETAG.fullmatch(etag):
                return "etag", etag
            modified = response.headers.get("Last-Modified")
            if modified:
                try:
                    date = parsedate_to_datetime(modified)
                except ValueError:
                    return None
                if date.tzinfo is not None:
                    return "last-modified", date.astimezone(timezone.utc).isoformat()
    except OSError:
        return None
    return None


def pdf_range_marker(url: str) -> tuple[str, str] | None:
    request = Request(url, headers={
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept-Encoding": "identity",
        "Range": "bytes=0-63",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            etag = response.headers.get("ETag", "")
            span = re.fullmatch(
                r"bytes 0-63/([1-9][0-9]{0,18})", response.headers.get("Content-Range", "")
            )
            if (
                response.status == 206
                and response.headers.get_content_type() == "application/pdf"
                and response.headers.get("Content-Encoding", "identity") == "identity"
                and span is not None
                and int(span[1]) >= 64
                and ETAG.fullmatch(etag)
                and not etag.startswith("W/")
                and response.read(5) == b"%PDF-"
            ):
                return "etag", etag
    except OSError:
        return None
    return None


class ContentFingerprint(HTMLParser):
    """Хэш содержимого одного явно заданного элемента HTML без обвязки страницы."""

    def __init__(self, selector: str | tuple[str, str]) -> None:
        super().__init__(convert_charrefs=False)
        self.selector = selector
        self.root: str | None = None
        self.depth = 0
        self.matches = 0
        self.parts: list[str] = []
        self.canonicals: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        props = dict(attrs)
        if tag == "link":
            self.collect_canonical(props)
        if isinstance(self.selector, tuple):
            attribute, value = self.selector
            selected = props.get(attribute) == value
        elif self.selector.startswith("#"):
            selected = props.get("id") == self.selector[1:]
        else:
            selected = tag == self.selector
        self.matches += int(selected)
        if self.depth:
            self.depth += int(tag == self.root)
            self.parts.append(self.get_starttag_text())
        elif selected:
            self.root = tag
            self.depth = 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "link":
            self.collect_canonical(dict(attrs))
        if self.depth:
            self.parts.append(self.get_starttag_text())

    def collect_canonical(self, attrs: dict[str, str | None]) -> None:
        href = attrs.get("href")
        if attrs.get("rel") == "canonical" and href:
            self.canonicals.add(href)

    def handle_endtag(self, tag: str) -> None:
        if self.depth:
            self.depth -= int(tag == self.root)
            if self.depth:
                self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.depth:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")

    def content(self) -> str | None:
        content = "".join(self.parts)
        if self.matches == 1 and self.depth == 0 and content.strip():
            return content
        return None


def html_content_marker(url: str, selector: str) -> tuple[str, str] | None:
    request = Request(url, headers={
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept": "text/html",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                return None
            data = response.read(HTML_LIMIT + 1)
            if len(data) > HTML_LIMIT:
                return None
            parser = ContentFingerprint(selector)
            parser.feed(data.decode(response.headers.get_content_charset() or "utf-8"))
            parser.close()
            content = parser.content()
            if content is not None:
                return "html-content-sha256", hashlib.sha256(content.encode()).hexdigest()
    except (OSError, UnicodeError, LookupError):
        return None
    return None


class RevisionMetadata(HTMLParser):
    """Читает только объявленные издателем метки редакции в заголовке HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.dates: set[str] = set()
        self.in_json_ld = False
        self.ended = False

    def add_date(self, value: str) -> None:
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return
        self.dates.add(stamp.isoformat())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.ended:
            return
        props = dict(attrs)
        if tag == "meta" and (
            props.get("property") or props.get("name") or props.get("itemprop")
        ) in {"article:modified_time", "og:updated_time", "dateModified", "last-modified"}:
            self.add_date(props.get("content") or "")
        elif tag == "script":
            self.in_json_ld = props.get("type") == "application/ld+json"

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_json_ld = False
        elif tag == "head":
            self.ended = True

    def handle_data(self, data: str) -> None:
        if self.in_json_ld:
            for date in re.findall(r'"dateModified"\s*:\s*"([^"]+)"', data):
                self.add_date(date)


def published_revision(url: str) -> tuple[str, str] | None:
    request = Request(url, headers={
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept": "text/html",
        "Range": f"bytes=0-{METADATA_LIMIT - 1}",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            if response.headers.get_content_type() != "text/html":
                return None
            metadata = RevisionMetadata()
            remaining = METADATA_LIMIT
            deadline = time.monotonic() + 8
            while remaining and time.monotonic() < deadline:
                # Не читаем тело страницы. При отсутствии конца заголовка в
                # пределах лимита проверка остаётся неполной.
                chunk = response.read1(min(1024, remaining))
                if not chunk:
                    return None
                remaining -= len(chunk)
                metadata.feed(chunk.decode("utf-8", errors="replace"))
                if metadata.ended:
                    break
            if metadata.ended and metadata.dates:
                return "html-revision", "|".join(sorted(metadata.dates))
    except OSError:
        return None
    return None


def augment_article_revision(url: str) -> tuple[str, str] | None:
    """Достаточно целой записи BlogPosting, привязанной к точному адресу статьи."""
    request = Request(url, headers={
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept": "text/html",
        "Accept-Encoding": "gzip",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                return None
            encoding = response.headers.get("Content-Encoding", "identity")
            if encoding not in {"gzip", "identity"}:
                return None
            inflater = zlib.decompressobj(31) if encoding == "gzip" else None
            data = bytearray()
            remaining = ARTICLE_METADATA_LIMIT
            deadline = time.monotonic() + 8
            while remaining and len(data) < ARTICLE_METADATA_LIMIT and time.monotonic() < deadline:
                chunk = response.read1(min(4096, remaining))
                if not chunk:
                    return None
                remaining -= len(chunk)
                space = ARTICLE_METADATA_LIMIT - len(data)
                data.extend(inflater.decompress(chunk, space) if inflater else chunk[:space])
                for script in JSON_LD_SCRIPT.finditer(data):
                    metadata = json.loads(script[1])
                    if not isinstance(metadata, dict) or metadata.get("@type") != "BlogPosting":
                        continue
                    if metadata.get("mainEntityOfPage", {}).get("@id") != url:
                        continue
                    stamp = datetime.fromisoformat(metadata["dateModified"])
                    if stamp.tzinfo is not None:
                        return "augment-article-modified", stamp.astimezone(timezone.utc).isoformat()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, zlib.error):
        return None
    return None


def provider_document(url: str, media_types: set[str]) -> bytes:
    request = Request(url, headers={"User-Agent": "ai-dev-team-source-index/1"})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        if response.status != 200 or response.headers.get_content_type() not in media_types:
            raise ValueError("Не получен документ ожидаемого формата.")
        data = response.read(HTML_LIMIT + 1)
        if len(data) > HTML_LIMIT:
            raise ValueError("Документ превышает предел сверки.")
        return data


def material_overview_content(url: str) -> tuple[str, str] | None:
    """Сверяет содержание обзора из действующей сборки, а не саму сборку."""
    try:
        home = provider_document(url, {"text/html"})
        bundle, = re.findall(rb'<script\b[^>]*\bsrc="(/static/angular/main\.[0-9a-f]+\.js)"', home)
        js = provider_document(
            url.rstrip("/") + bundle.decode("ascii"),
            {"application/javascript", "text/javascript"},
        )
        version, = set(re.findall(rb'\bcarbonVersion:"([0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9-]+)"', js))
        filename, = re.findall(
            rb'\{"slug":"","exportedCarbonFileId":"([0-9a-f-]{36}\.json)",'
            rb'"carbonPath":"m3/pages/material-design"\}', js,
        )
        path = b"_dsm/content/m3/" + version + b"/" + filename
        data = json.loads(provider_document(url + path.decode("ascii"), {"application/json"}))
        sections = data.get("sections")
        if data.get("slug") != "material-design" or not isinstance(sections, list) or not sections:
            return None
        data.pop("updatedTimestamp", None)
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return "material-overview-json-sha256", hashlib.sha256(payload.encode()).hexdigest()
    except (OSError, ValueError, AttributeError):
        return None


def xem7_article_content(url: str) -> tuple[str, str] | None:
    """Сверяет опубликованные заголовок и тело статьи без обвязки X."""
    try:
        page = provider_document(url, {"text/html"}).decode("utf-8")
        article_id = re.escape(XEM7_ARTICLE_ID)
        if re.search(rf'"rest_id"\s*:\s*"{article_id}"', page.replace("\\", "")) is None:
            return None
        parts = []
        for selector in (("data-article-part", "title"), ("data-article-body-html", "")):
            parser = ContentFingerprint(selector)
            parser.feed(page)
            parser.close()
            content = parser.content()
            if parser.canonicals != {url} or content is None:
                return None
            parts.append(content)
        payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
        return "x-article-html-sha256", hashlib.sha256(payload).hexdigest()
    except (OSError, ValueError):
        return None


PROVIDER_MARKERS = {
    ("AUGR", AUGMENT_GUIDE): augment_article_revision,
    ("MD3", MATERIAL_HOME): material_overview_content,
    ("XEM7", XEM7_POST): xem7_article_content,
    ("XEM7", XEM7_ARTICLE): xem7_article_content,
}


def git_path_marker(url: str) -> tuple[str, str] | None:
    headers = {
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept": "application/vnd.github+json",
    }
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    repository = parts.path.removesuffix("/commits")
    path = quote(query["path"][0].strip("/"))
    ref = urlencode({"ref": query["sha"][0]}) if query.get("sha") else ""
    endpoint = f"https://api.github.com{repository}/contents/{path}"
    if ref:
        endpoint += "?" + ref
    opener = build_opener(NoRedirect())
    try:
        # История коммитов продолжает содержать старый путь после удаления.
        with opener.open(Request(endpoint, method="HEAD", headers=headers), timeout=8) as found:
            if found.status != 200:
                return None
        with opener.open(Request(url, headers=headers), timeout=8) as response:
            data = response.read(METADATA_LIMIT + 1)
        if len(data) > METADATA_LIMIT:
            return None
        revision = json.loads(data)[0]["sha"]
        if isinstance(revision, str) and COMMIT.fullmatch(revision):
            return "git-path-commit", revision
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        return None
    return None


def git_path_target(url: str) -> bool:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    return (
        parts.netloc == "api.github.com"
        and bool(re.fullmatch(r"/repos/[^/]+/[^/]+/commits", parts.path))
        and query.get("per_page") == ["1"]
        and len(query.get("path", [])) == 1
    )


def github_release_marker(url: str, asset_name: str) -> tuple[str, str] | None:
    request = Request(url, headers={
        "User-Agent": "ai-dev-team-source-index/1",
        "Accept": "application/vnd.github+json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            data = response.read(RELEASE_METADATA_LIMIT + 1)
        if len(data) > RELEASE_METADATA_LIMIT:
            return None
        assets = [asset for asset in json.loads(data)["assets"] if asset["name"] == asset_name]
        if len(assets) == 1 and isinstance(assets[0].get("digest"), str):
            algorithm, _, digest = assets[0]["digest"].partition(":")
            if algorithm == "sha256" and SHA256.fullmatch(digest):
                return "github-release-sha256", digest
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def target_marker(
    url: str, html_revision: bool, confirm: bool, *,
    pdf_range: bool = False, content_root: str | None = None, same_origin_docx: bool = False,
) -> tuple[str, str] | None:
    if git_path_target(url):
        return git_path_marker(url)
    parts = urlsplit(url)
    if parts.netloc == "api.github.com" and re.fullmatch(r"/repos/[^/]+/[^/]+/releases/latest", parts.path):
        assets = parse_qs(parts.query).get("asset", [])
        if len(assets) == 1:
            return github_release_marker(url.partition("?")[0], assets[0])
        return None
    def read_marker() -> tuple[str, str] | None:
        if content_root is not None:
            return html_content_marker(url, content_root)
        if pdf_range:
            return pdf_range_marker(url)
        if same_origin_docx:
            return read_version_marker(url, same_origin_docx=True)
        return read_version_marker(url)

    marker = read_marker()
    if marker is None and html_revision and not (pdf_range or content_root or same_origin_docx):
        return published_revision(url)
    if confirm and marker != read_marker():
        return None
    return marker


def read_targets(source: dict, expected: set[str]) -> tuple[dict[str, list[str]], dict[str, str]]:
    targets = source.get("index_targets", {})
    unresolved = source.get("index_unresolved_units", {})
    local_units = source.get("index_local_units", [])
    if not isinstance(local_units, list) or not all(isinstance(item, str) for item in local_units):
        raise ValueError("Локальные производные единицы должны быть перечислены по id.")
    if (
        not isinstance(targets, dict) or not isinstance(unresolved, dict)
        or not all(isinstance(reason, str) and reason.strip() for reason in unresolved.values())
    ):
        raise ValueError("Ожидаются адреса и причины пропусков по идентификаторам единиц.")
    routed = set(targets) | set(local_units) | set(unresolved)
    if routed != expected or len(routed) != len(targets) + len(local_units) + len(unresolved):
        raise ValueError("Адреса, локальные производные и пропуски должны покрывать индекс без пересечений.")
    for urls in targets.values():
        if not isinstance(urls, list) or not urls or not all(
            isinstance(url, str) and public_https(url) for url in urls
        ):
            raise ValueError("Для каждой единицы нужны явные адреса HTTPS.")
    return targets, unresolved


def observe(
    targets: dict[str, list[str]], html_revision: bool = False, confirm: bool = False,
    *, pdf_range: bool = False, content_roots: dict[str, str] | None = None,
    same_origin_docx: bool = False,
    source_id: str | None = None,
) -> tuple[dict, list[str]]:
    urls = sorted({url for unit_urls in targets.values() for url in unit_urls})
    roots = content_roots or {}

    def inspect(url: str) -> tuple[str, str] | None:
        provider_marker = PROVIDER_MARKERS.get((source_id, url))
        if provider_marker is not None:
            marker = provider_marker(url)
            return marker if marker is not None and marker == provider_marker(url) else None
        return target_marker(
            url, html_revision, confirm, pdf_range=pdf_range,
            content_root=roots.get(url), same_origin_docx=same_origin_docx,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        markers_by_url = dict(zip(urls, executor.map(inspect, urls), strict=True))
    units = {}
    missing = []
    for unit_id, unit_urls in sorted(targets.items()):
        if any(markers_by_url[url] is None for url in unit_urls):
            missing.append(unit_id)
            continue
        # Учитываем все явно перечисленные представления одной единицы.
        markers = [(url, markers_by_url[url]) for url in sorted(set(unit_urls))]
        encoded = json.dumps(markers, separators=(",", ":"), ensure_ascii=True).encode()
        units[unit_id] = {
            "locator": unit_urls[0],
            "fingerprint": hashlib.sha256(encoded).hexdigest(),
        }
    return {
        "scope": "registered-unit-http-metadata-v1",
        "complete": not missing,
        "evidence": [
            "Метаданные HTTP, дата редакции издателя, метка пути Git или SHA-256 материала."
        ],
        "units": units,
    }, missing


def local_snapshot_targets(
    source_dir: Path, items: list[dict], snapshot_units: list[str] | None = None,
) -> dict[str, tuple[Path, str]]:
    project = source_dir.resolve().parents[2]
    directory = source_dir.resolve()
    targets = {}
    for row in items:
        if snapshot_units is not None and row["id"] not in snapshot_units:
            continue
        item = directory / row["path"]
        card = (item if item.name == "item.yml" else item / "item.yml").resolve()
        if not card.is_relative_to(directory):
            raise ValueError("Путь к карточке выходит за пределы источника.")
        data = yaml.safe_load(card.read_text(encoding="utf-8"))
        declared = data.get("primary_file", {})
        if declared:
            path = (project / declared["location"]).resolve()
            digest = declared["content_hash"].removeprefix("sha256:")
        elif snapshot_units is not None:
            verification = yaml.safe_load(
                (card.parent / "verification.yml").read_text(encoding="utf-8")
            )
            path = (card.parent / verification["artifact"]).resolve()
            fingerprint = verification["hash"]
            if fingerprint["algorithm"] != "sha256":
                raise ValueError("Для закреплённого файла требуется SHA-256.")
            digest = fingerprint["value"]
        else:
            continue
        if not path.is_relative_to(directory) or not SHA256.fullmatch(digest):
            raise ValueError("Файл или SHA-256 не соответствует карточке единицы.")
        targets[row["id"]] = (path, digest)
    if snapshot_units is not None and set(targets) != set(snapshot_units):
        raise ValueError("Не все объявленные локальные копии присутствуют в индексе.")
    return targets


def observe_local(source_dir: Path, targets: dict[str, tuple[Path, str]]) -> tuple[dict, list[str]]:
    project = source_dir.resolve().parents[2]
    units = {}
    missing = []
    for unit_id, (path, expected) in sorted(targets.items()):
        try:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            missing.append(f"{unit_id}: файл отсутствует или недоступен")
            continue
        if actual != expected:
            missing.append(f"{unit_id}: SHA-256 не совпал с карточкой")
            continue
        units[unit_id] = {"locator": path.relative_to(project).as_posix(), "fingerprint": actual}
    return {
        "scope": "registered-local-snapshot-integrity-v1",
        "complete": not missing,
        "evidence": ["Сверка SHA-256 закреплённой локальной копии. Внешняя публикация не проверялась."],
        "units": units,
    }, missing


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", choices=(HTTP_ADAPTER, LOCAL_ADAPTER), default=HTTP_ADAPTER)
    parser.add_argument("operation", choices=("probe", "index"))
    parser.add_argument("source_id")
    parser.add_argument("source_dir", type=Path)
    args = parser.parse_args()
    result = {
        "contract_version": 2,
        "operation": args.operation,
        "source_id": args.source_id,
        "adapter": args.adapter,
        "artifacts": [],
    }
    try:
        check(result, args)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, yaml.YAMLError):
        status = "unsupported-adapter" if args.operation == "probe" else "invalid-registry"
        result.update(status=status, message="Проверьте карточку, индекс единиц и настройки маршрута сверки.")
    print(json.dumps(result, ensure_ascii=False))


def check(result: dict, args: argparse.Namespace) -> None:
    directory = args.source_dir
    source = yaml.safe_load((directory / "source.yml").read_text(encoding="utf-8"))
    if source["id"] != args.source_id or source["adapter"] != args.adapter:
        raise ValueError("Карточка не соответствует вызову адаптера.")
    if source.get("retrieval_mode") == "blocked":
        status = "permission-denied" if args.operation == "probe" else "access-limited"
        result.update(status=status, message="Карточка блокирует получение материала. Запрос не выполнялся.")
        return
    rows = yaml.safe_load((directory / "items.yml").read_text(encoding="utf-8"))["items"]
    items = [row for row in rows if row.get("status") != "rejected"]
    if args.adapter == LOCAL_ADAPTER:
        snapshot_units = source.get("index_snapshot_units")
        if snapshot_units is not None and (
            not isinstance(snapshot_units, list) or not snapshot_units
            or not all(isinstance(item, str) for item in snapshot_units)
        ):
            raise ValueError("Ожидается список идентификаторов закреплённых копий.")
        if source.get("storage_strategy") != "local_only" and snapshot_units is None:
            raise ValueError("Этот способ проверяет только зарегистрированные локальные копии.")
        targets = local_snapshot_targets(directory, items, snapshot_units)
        if not targets:
            result.update(
                status="unsupported-adapter" if args.operation == "probe" else "invalid-registry",
                message="В карточках единиц нет закреплённого локального файла с SHA-256.",
            )
        elif args.operation == "probe":
            result.update(status="ready", message="Закреплённые пути и SHA-256 локальных копий прочитаны.")
        else:
            observation, missing = observe_local(directory, targets)
            index_result(result, observation, missing)
        return
    targets, unresolved = read_targets(source, {item["id"] for item in items})
    content_roots = source.get("index_content_roots", {})
    target_urls = {target for urls in targets.values() for target in urls}
    if not isinstance(content_roots, dict) or any(
        url not in target_urls
        or not isinstance(selector, str)
        or not re.fullmatch(r"(?:main|article|#[a-zA-Z][\w-]*)", selector)
        for url, selector in content_roots.items()
    ):
        raise ValueError("Раздел HTML должен быть указан для зарегистрированного адреса.")
    if source.get("storage_strategy") == "local_only" and (
        source.get("index_git_upstream") is not True
        or not all(git_path_target(url) for urls in targets.values() for url in urls)
    ):
        raise ValueError("Для локальной копии допустим только явно заданный путь канонического репозитория.")
    reasons = [f"{unit}: {reason}" for unit, reason in sorted(unresolved.items())]
    if not targets:
        result.update(
            status="unsupported-adapter" if args.operation == "probe" else "invalid-registry",
            message="Нет подтверждённых адресов для сверки. " + " / ".join(reasons),
        )
    elif args.operation == "probe":
        result.update(status="ready", message="Адреса объявленных материалов проверены.")
    else:
        observation, missing = observe(
            targets,
            html_revision=source.get("index_html_revision") is True,
            confirm=source.get("index_confirm_markers") is True,
            pdf_range=source.get("index_pdf_range") is True,
            content_roots=content_roots,
            same_origin_docx=source.get("index_same_origin_docx") is True,
            source_id=args.source_id,
        )
        details = [f"{unit}: нет версионной метки" for unit in missing] + reasons
        index_result(result, observation, details)


def index_result(result: dict, observation: dict, missing: list[str]) -> None:
    observation["complete"] = not missing
    if missing:
        status = "partial" if observation["units"] else "access-limited"
        result.update(status=status, message="Не проверено: " + " / ".join(missing))
    else:
        result.update(status="synced", message=observation["evidence"][0])
    if observation["units"]:
        result["observation"] = observation


if __name__ == "__main__":
    main()
