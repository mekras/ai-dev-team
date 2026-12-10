#!/usr/bin/env python3
"""Собирает автономную визуализацию из графа и карточек требований."""

import json
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "docs/05-requirements/README.md"
GRAPH = ROOT / ".ai-dev-team/project-impact.json"
OUTPUT = ROOT / ".ai-dev-team/local/ontology-connected.html"
TEMPLATE = Path(__file__).with_name("project-ontology.html")

DEFINITION = re.compile(r"^\[([^\]^]+)\]:\s*(<[^>]+>|\S+)", re.MULTILINE)
LINK = re.compile(
    r"(?<!!)\[([^\[\]^][^\[\]]*)\]"
    r"(?:\((<[^>]+>|[^()\s]+)\)|\[([^\[\]]*)\])"
)
SECTION = re.compile(r"^## (.+)$", re.MULTILINE)
BASIS_SECTIONS = {"Основание", "Основание и связи"}
CARD_SECTIONS = BASIS_SECTIONS | {"Связи", "Реализация", "Проверка", "Проверка требования"}


def href(path):
    return quote(Path(os.path.relpath(path, OUTPUT.parent)).as_posix(), safe="/")


def read_cards():
    cards = {}
    for match in LINK.finditer(INDEX.read_text(encoding="utf-8")):
        title, target, _ = match.groups()
        if not target or not re.match(r"^(БТ|ПТ|ФТ|КАЧ|ПР|БП)-\d+\. ", title):
            continue
        path = (INDEX.parent / target).resolve()
        cards[path] = {
            "id": title.split(". ", 1)[0],
            "title": title,
            "href": href(path),
            "basis": [],
            "dependents": [],
            "implementation": [],
            "related": [],
            "basisNotes": [],
        }
    return cards


def link_target(path, target):
    parts = urlsplit(target.strip("<>"))
    if parts.scheme in {"http", "https"}:
        return None, target.strip("<>")
    if parts.scheme or parts.netloc:
        return None, None
    destination = (path.parent / unquote(parts.path)).resolve() if parts.path else path
    if not destination.is_relative_to(ROOT) or not destination.exists():
        return None, None
    fragment = f"#{quote(unquote(parts.fragment), safe='-')}" if parts.fragment else ""
    return destination, href(destination) + fragment


def read_card_links(cards):
    for path, card in cards.items():
        source = path.read_text(encoding="utf-8")
        definitions = {key.casefold(): value for key, value in DEFINITION.findall(source)}
        body = re.sub(r"^\[\^.+?\]:.*(?:\n[ \t]+[^\n]*)*", "", source, flags=re.MULTILINE)
        parts = SECTION.split(DEFINITION.sub("", body))
        for heading, content in zip(parts[1::2], parts[2::2]):
            if heading not in CARD_SECTIONS:
                continue
            if heading in BASIS_SECTIONS and content.strip():
                note = LINK.sub(r"\1", content)
                note = re.sub(r"\[\^[^\]]+\]|`", "", note)
                card["basisNotes"].append(" ".join(note.split()))
            for match in LINK.finditer(content):
                label, target, reference = match.groups()
                target = target or definitions.get((reference or label).casefold())
                if not target:
                    continue
                destination, url = link_target(path, target)
                if not url or destination in {path, INDEX}:
                    continue
                linked = cards.get(destination)
                prefix = content[content.rfind("\n", 0, match.start()) + 1:match.start()]
                explicit_basis = prefix.strip().lower().startswith("- опирается на")
                title = linked["title"] if linked else " ".join(label.replace("`", "").split())
                item = {
                    "title": title,
                    "href": url,
                    "detail": heading,
                }
                if linked:
                    item["id"] = linked["id"]
                if heading in BASIS_SECTIONS or explicit_basis:
                    card["basis"].append(item)
                    if linked:
                        linked["dependents"].append({
                            "id": card["id"],
                            "title": card["title"],
                            "href": card["href"],
                            "detail": f"Ссылка в разделе «{heading}»",
                        })
                elif heading == "Связи":
                    relation = re.fullmatch(r"\s*-\s+([^\[\n]+)", prefix)
                    if relation:
                        item["detail"] = relation[1].strip()
                    card["related"].append(item)
                else:
                    card["implementation"].append(item)
    for card in cards.values():
        for key in ("basis", "dependents", "implementation", "related"):
            unique = {(entry["href"], entry["detail"]): entry for entry in card[key]}
            card[key] = list(unique.values())


def read_graph(cards):
    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    memberships = []
    for path, card in cards.items():
        relative = path.relative_to(ROOT).as_posix()
        for node in graph["nodes"]:
            patterns = [
                *node.get("paths", []),
                *(entry["path"] for entry in node.get("representations", [])),
            ]
            if any(fnmatchcase(relative, pattern) for pattern in patterns):
                memberships.append({"from": card["id"], "to": node["id"]})
    return {
        "nodes": [
            {
                "id": node["id"],
                "title": node["title"],
                "type": node["semantic_type"],
                "kind": node["kind"],
            }
            for node in graph["nodes"]
        ],
        "edges": graph["edges"],
        "memberships": memberships,
        "href": href(GRAPH),
    }


def main():
    cards = read_cards()
    read_card_links(cards)
    data = {"cards": list(cards.values()), "graph": read_graph(cards)}
    # Значения из Markdown не должны закрывать элемент script.
    json_text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    page = TEMPLATE.read_text(encoding="utf-8").replace("__ONTOLOGY_DATA__", json_text)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(page, encoding="utf-8")
    print(OUTPUT)


if __name__ == "__main__":
    main()
